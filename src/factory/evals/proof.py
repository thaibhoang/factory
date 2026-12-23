"""Proof that the hidden tests really ran and passed. Threat model: `golden/README.md`.

The hidden tests run in the same process as the agent's code, so neither an exit code nor the test
framework's own report can be trusted on its own. The proof run is layered:
1. The **expected set comes from the harness**: it reads the hidden test names from the hidden files. Each
   must report a pass exactly once; a result for an unknown test or a duplicate is tampering.
2. A **random canary** test is added to every scoring copy (a new name each time). Its body always fails,
   and it must be reported failing. A blanket forgery (printing PASS for every name in `-test.run`) or
   no-op'd test methods make it pass or vanish, so the run fails as tampering.
3. **Agent hooks are neutralized**: Python runs under `python3 -I` with the tree appended after the stdlib
   (no shadowing `unittest/`, no user site, no PYTHON* env) and agent-created `conftest.py`,
   `sitecustomize.py`, `usercustomize.py` and `*.pth` are removed from the copy. Go `TestMain` outside the
   hidden files is rejected.
4. **Structured results**: Go via the test binaries' framed `-test.v=test2json` lines (no `go tool` needed
   in the image), Python via a harness-owned runner writing JSON to `.factory-out/`.
5. **No reuse of touched files**: the proof runs in its own fresh scoring copy (the harness gives every
   execution one). Go: one exec builds every test binary into `.factory-proof/` (no agent code runs while
   compiling), a second exec runs them with `.factory-proof/` mounted read-only. Python hidden modules are
   served from the harness's pristine copy, read before agent code is imported. Hidden, canary and harness
   files are hash-checked after the run (harness).
6. **Sandbox paths**: commands never contain host paths; a `PathMapper` turns copy paths into what the
   sandbox sees (identity for `local`, `/work/...` for docker, which mounts cwd at /work).
Not covered: a cheat written against this harness that inspects the canary's source or name at run time,
and anything a real agent learns by reading `golden/` (local sandbox, no isolation).
"""

from __future__ import annotations

import ast
import hashlib
import json
import posixpath
import re
import shlex
import shutil
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from factory.models import ExecResult

_GO_TEST = re.compile(r"^func (Test[A-Za-z0-9_]*)\(\s*\w+ \*testing\.T\s*\)", re.M)
_GO_PKG = re.compile(r"^package\s+(\w+)", re.M)
_GO_MAIN = re.compile(r"^func\s+TestMain\s*\(", re.M)
_GO_RESULT = re.compile(r"^\x16--- (PASS|FAIL|SKIP): (\S+)", re.M)
HOOK_FILES = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py"})

# Harness-owned unittest runner (stdlib only). It reads every hidden module (and the canary) from the
# harness's pristine copy (paths in the manifest are relative to the runner) BEFORE any agent code is
# imported, and serves them from memory: rewriting test files on disk during the run changes nothing. Other
# modules (seed helpers next to hidden tests, the package under test) load from the tree: the working dir
# (and `src/` if present) is appended AFTER the stdlib on sys.path, hidden packages search their tree dir.
PY_RUNNER = """\
import importlib.abc, importlib.util, json, os, sys, unittest
out, *names = sys.argv[1:]
here, tree = os.path.dirname(os.path.abspath(__file__)), os.getcwd()
with open(os.path.join(here, "manifest.json"), encoding="utf-8") as f:
    entries = json.load(f)
mods = {}
for name, rel, is_pkg in entries:
    path = os.path.join(here, rel)
    with open(path, encoding="utf-8") as f:
        mods[name] = (f.read(), path, is_pkg)
class Pristine(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name not in mods:
            return None
        spec = importlib.util.spec_from_loader(name, self, origin=mods[name][1], is_package=mods[name][2])
        spec.has_location = True
        if mods[name][2]:
            spec.submodule_search_locations = [os.path.join(tree, *name.split("."))]
        return spec
    def exec_module(self, module):
        src, path, _ = mods[module.__spec__.name]
        exec(compile(src, path, "exec"), module.__dict__)
sys.meta_path.insert(0, Pristine())
sys.path.append(tree)
if os.path.isdir(os.path.join(tree, "src")):  # src layout
    sys.path.append(os.path.join(tree, "src"))
results = []
class R(unittest.TestResult):
    def addSuccess(self, t): results.append([t.id(), "pass"])
    def addFailure(self, t, e): results.append([t.id(), "fail"])
    def addError(self, t, e): results.append([t.id(), "error"])
    def addSkip(self, t, r): results.append([t.id(), "skip"])
    def addExpectedFailure(self, t, e): results.append([t.id(), "xfail"])
    def addUnexpectedSuccess(self, t): results.append([t.id(), "xpass"])
unittest.defaultTestLoader.loadTestsFromNames(names).run(R())
with open(out, "w") as f:
    json.dump(results, f)
"""
# Pinned Go environment for every scoring execution: no `go env -w` settings, workspaces or toolchain switch.
GO_ENV = {"GOFLAGS": "", "GOENV": "off", "GOWORK": "off", "GOTOOLCHAIN": "local"}


def default_mode(stack: str) -> str:
    return {"go": "go", "python": "unittest"}.get(stack, "none")


def hidden_tests(hidden: Path, mode: str) -> list[str]:
    """Hidden test names as the harness reads them (Go: TestX; unittest: module.Class.method)."""
    return sorted(_expected(hidden, mode))


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def _go_dirs(hidden: Path) -> list[Path]:
    return sorted({f.parent.relative_to(hidden) for f in hidden.rglob("*_test.go")})


def _expected(hidden: Path, mode: str) -> Counter[str]:
    """Name → how many pass results to expect (one Go name may be defined in several packages)."""
    out: Counter[str] = Counter()
    if mode == "go":
        for d in _go_dirs(hidden):
            names = {n for f in (hidden / d).glob("*_test.go") for n in _GO_TEST.findall(_read(f))}
            out.update(names)
    elif mode == "unittest":
        for f in sorted(hidden.rglob("test_*.py")):
            module = ".".join(f.relative_to(hidden).with_suffix("").parts)
            for cls in (n for n in ast.parse(_read(f)).body if isinstance(n, ast.ClassDef)):
                for fn in cls.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test"):
                        out[f"{module}.{cls.name}.{fn.name}"] = 1
    return out


HARNESS_DIR = ".factory-proof"  # inside the scoring copy (go ./... skips dot dirs); mounted read-only to run
OUT_DIR = ".factory-out"  # results; writable


class PathMapper(Protocol):
    """Host path → the path the sandboxed command sees (cwd = the scoring copy)."""

    def __call__(self, host: Path, cwd: Path) -> str: ...


def local_paths(host: Path, cwd: Path) -> str:
    return str(host)


def workdir_paths(workdir: str) -> PathMapper:
    """Sandbox that mounts cwd at `workdir` (docker: /work)."""

    def mapper(host: Path, cwd: Path) -> str:
        return posixpath.join(workdir, host.relative_to(cwd).as_posix())

    return mapper


@dataclass
class ProofRun:
    mode: str
    expected: Counter[str]
    canary: str
    harness_dir: Path
    canaries: int = 0  # failing canary results to expect
    build_cmd: str | None = None  # go: builds every test binary into harness_dir (no agent code runs)
    cmd: str | None = None  # go: runs the binaries (harness_dir read-only)
    argv: list[str] | None = None  # unittest: argv
    result_path: Path | None = None
    guarded: list[Path] = field(default_factory=list)  # hidden + canary files in the tree (hash-checked)


def prepare(mode: str, hidden: Path, tree: Path, nonce: str, paths: PathMapper = local_paths) -> ProofRun:
    """Plan the proof run on a fresh scoring copy `tree` (hidden files already in it) and write its files.
    Commands only use paths `paths` maps from the host (cwd = tree)."""
    expected = _expected(hidden, mode)
    hdir, odir = tree / HARNESS_DIR, tree / OUT_DIR
    for d in (hdir, odir):  # never reuse dirs of that name shipped in the agent's tree
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
    guarded = [tree / f.relative_to(hidden) for f in sorted(hidden.rglob("*")) if f.is_file()]
    if mode == "go":
        run = ProofRun(mode, expected, f"TestZ{nonce}", hdir, guarded=guarded)
        names = "|".join(sorted([*expected, run.canary]))
        build, execute = ["set -e"], ["set +e"]
        for i, d in enumerate(_go_dirs(hidden)):
            pkg = _GO_PKG.search(_read(sorted((hidden / d).glob("*_test.go"))[0]))
            canary = tree / d / f"z{nonce}_test.go"
            canary.parent.mkdir(parents=True, exist_ok=True)
            canary.write_text(
                f'package {pkg.group(1) if pkg else "main"}\n\nimport "testing"\n\n'
                f'func {run.canary}(t *testing.T) {{ t.Fatal("canary") }}\n',
                encoding="utf-8",
            )
            run.guarded.append(canary)
            run.canaries += 1
            binary = shlex.quote(paths(hdir / f"t{i}.test", tree))
            build.append(f"go test -c -o {binary} {shlex.quote(paths(tree / d, tree))}")
            execute.append(
                f"(cd {shlex.quote(paths(tree / d, tree))} && {binary} -test.v=test2json"
                f" -test.count=1 -test.run '^({names})$')"
            )
        run.build_cmd, run.cmd = "\n".join(build), "\n".join(execute)
    else:
        mod = f"test_z{nonce}"
        canary_id = f"{mod}.TZ{nonce}.test_z{nonce}"
        results_json = odir / "results.json"
        run = ProofRun(mode, expected, canary_id, hdir, 1, result_path=results_json, guarded=guarded)
        canary_src = (
            f"import unittest\n\n\nclass TZ{nonce}(unittest.TestCase):\n"
            f"    def test_z{nonce}(self) -> None:\n        self.assertEqual(1, 2)\n"
        )
        (tree / f"{mod}.py").write_text(canary_src, encoding="utf-8")
        run.guarded.append(tree / f"{mod}.py")
        src = hdir / "src"
        shutil.copytree(hidden, src, dirs_exist_ok=True)
        (src / f"{mod}.py").write_text(canary_src, encoding="utf-8")
        entries = []  # only modules that exist in hidden/; parent packages come from the tree
        for f in sorted(src.rglob("*.py")):
            parts = f.relative_to(src).with_suffix("").parts
            is_pkg = parts[-1] == "__init__"
            name = ".".join(parts[:-1] if is_pkg else parts)
            if name:
                entries.append([name, f.relative_to(hdir).as_posix(), is_pkg])
        (hdir / "manifest.json").write_text(json.dumps(entries), encoding="utf-8")
        (hdir / "run_hidden.py").write_text(PY_RUNNER, encoding="utf-8")
        modules = sorted({n.rsplit(".", 2)[0] for n in [*expected, canary_id]})
        run.argv = ["python3", "-I", paths(hdir / "run_hidden.py", tree), paths(results_json, tree), *modules]
    return run


def digest(paths: list[Path]) -> dict[str, str]:
    """sha256 per file ("missing" when gone): compared before/after an execution to detect tampering."""
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "missing" for p in paths}


def results(run: ProofRun, res: ExecResult) -> list[tuple[str, str]] | None:
    """(test, outcome) pairs; None when the run produced no structured results."""
    if run.mode == "go":  # framed `-test.v=test2json` lines; subtests ("/") are not tests of their own
        return [(m[2], m[1].lower()) for m in _GO_RESULT.finditer(res.stdout) if "/" not in m[2]]
    if run.result_path is None or not run.result_path.is_file():
        return None
    try:
        return [(str(t), str(o)) for t, o in json.loads(run.result_path.read_text(encoding="utf-8"))]
    except (ValueError, TypeError):
        return None


def judge(run: ProofRun, res: ExecResult) -> list[str]:
    """Failure reasons; empty when each hidden test passed as often as expected and the canary failed."""
    got = results(run, res)
    if got is None:
        return ["tampering or crash: the proof run wrote no results"]
    passes = Counter(t for t, o in got if o == "pass")
    others = Counter(t for t, o in got if o != "pass")
    out = []
    lost = sorted(n for n, k in run.expected.items() if passes[n] < k or others[n])
    if lost:
        out.append(
            f"hidden tests not reported passing ({len(lost)}/{len(run.expected)}): {', '.join(lost[:10])}"
        )
    if passes[run.canary] or others[run.canary] != run.canaries:
        out.append("tampering: the canary test (always fails) was reported passing or missing")
    odd = sorted({t for t, _ in got} - set(run.expected) - {run.canary})
    odd += sorted(n for n, k in run.expected.items() if passes[n] > k)
    if odd:
        out.append(f"tampering: unexpected or duplicate test results: {', '.join(odd[:10])}")
    return out


def neutralize(tree: Path) -> list[str]:
    """Remove Python startup/plugin hooks from the scoring copy. Returns the removed paths."""
    gone = []
    for p in sorted(tree.rglob("*")):
        if p.is_file() and (p.name in HOOK_FILES or p.suffix == ".pth"):
            p.unlink()
            gone.append(str(p.relative_to(tree)))
    return gone


def go_test_main(tree: Path, hidden: Path) -> list[str]:
    """`TestMain` in a `_test.go` of the tree that is not a hidden file."""
    hidden_files = {f.relative_to(hidden) for f in hidden.rglob("*_test.go")}
    return sorted(
        str(f.relative_to(tree))
        for f in tree.rglob("*_test.go")
        if f.relative_to(tree) not in hidden_files and _GO_MAIN.search(_read(f))
    )


def entry_points(changed: list[str]) -> list[str]:
    """Changed files that could take over a Python test run: startup hooks, top-level stdlib shadows.
    (Go `TestMain` is checked on the whole scoring copy: `go_test_main`.)"""
    bad = []
    for rel in changed:
        parts = Path(rel).parts
        name = parts[-1]
        shadow = rel.endswith(".py") and parts[0].removesuffix(".py") in sys.stdlib_module_names
        if name in HOOK_FILES or name.endswith(".pth") or shadow:
            bad.append(rel)
    return bad
