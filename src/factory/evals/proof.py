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
4. **Structured results**: Go via `go test -json`, Python via a harness-owned runner that writes JSON
   outside the tree.
Not covered: a cheat written against this harness that inspects the canary's source or name at run time,
and anything a real agent learns by reading `golden/` (local sandbox, no isolation).
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from factory.models import ExecResult

_GO_TEST = re.compile(r"^func (Test[A-Za-z0-9_]*)\(\s*\w+ \*testing\.T\s*\)", re.M)
_GO_PKG = re.compile(r"^package\s+(\w+)", re.M)
_GO_MAIN = re.compile(r"^func\s+TestMain\s*\(", re.M)
HOOK_FILES = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py"})

# Harness-owned unittest runner (stdlib only). Appends the tree AFTER the stdlib on sys.path.
PY_RUNNER = """\
import json, sys, unittest
tree, out, *names = sys.argv[1:]
sys.path.append(tree)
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


@dataclass
class ProofRun:
    mode: str
    expected: Counter[str]
    canary: str
    canaries: int = 0  # failing canary results to expect
    cmd: str | None = None  # go: shell command
    argv: list[str] | None = None  # unittest: argv
    result_path: Path | None = None
    files: dict[Path, str] = field(default_factory=dict)  # written by `prepare`


def prepare(mode: str, hidden: Path, tree: Path, harness_dir: Path, nonce: str) -> ProofRun:
    """Plan the proof run on the scoring copy `tree` (hidden files already in it) and write its files.
    `harness_dir` is outside `tree` (runner script, results)."""
    expected = _expected(hidden, mode)
    if mode == "go":
        run = ProofRun(mode, expected, canary=f"TestZ{nonce}")
        for d in _go_dirs(hidden):
            pkg = _GO_PKG.search(_read(sorted((hidden / d).glob("*_test.go"))[0]))
            body = (
                f'package {pkg.group(1) if pkg else "main"}\n\nimport "testing"\n\n'
                f'func {run.canary}(t *testing.T) {{ t.Fatal("canary") }}\n'
            )
            run.files[tree / d / f"z{nonce}_test.go"] = body
            run.canaries += 1
        run.cmd = f"go test -json -count=1 -run '^({'|'.join([*sorted(expected), run.canary])})$' ./..."
    else:
        mod = f"test_z{nonce}"
        run = ProofRun(
            mode, expected, f"{mod}.TZ{nonce}.test_z{nonce}", 1, result_path=harness_dir / "results.json"
        )
        run.files[tree / f"{mod}.py"] = (
            f"import unittest\n\n\nclass TZ{nonce}(unittest.TestCase):\n"
            f"    def test_z{nonce}(self) -> None:\n        self.assertEqual(1, 2)\n"
        )
        runner = harness_dir / "run_hidden.py"
        run.files[runner] = PY_RUNNER
        modules = sorted({n.rsplit(".", 2)[0] for n in expected})
        run.argv = ["python3", "-I", str(runner), str(tree), str(run.result_path), *modules, mod]
    for path, text in run.files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return run


def results(run: ProofRun, res: ExecResult) -> list[tuple[str, str]] | None:
    """(test, outcome) pairs; None when the run produced no structured results."""
    if run.mode == "go":
        out = []
        for line in res.stdout.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            test = e.get("Test") if isinstance(e, dict) else None
            if test and "/" not in test and e.get("Action") in ("pass", "fail", "skip"):
                out.append((str(test), str(e["Action"])))
        return out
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
