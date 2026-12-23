"""Proof that the protected acceptance tests really ran and passed (ideas from `factory.evals.proof`).

Code under test runs inside the test runner's process, so exit codes and printed summaries can be forged.
When a subject has protected test files, the test run is repeated in a **scoring copy** of the worktree:
- the protected test files are written from their **pristine** copies (factory state, not the worktree);
- the **expected set** is parsed from those pristine files (Go `func TestX(t *testing.T)`, pytest
  `def test_x` / `class TestX: def test_y`); each must be reported passed (parametrized cases: all of them),
  and a result for an unknown test or the same case twice is tampering;
- a **random canary** test (new name per run) is added and must be reported failing exactly once: a blanket
  forgery or a neutered runner makes it pass or vanish;
- results are **structured and written outside the copy** (Go test binaries' framed `-test.v=test2json`
  lines, built in one exec and run in another; pytest `--junitxml` into the run dir).
- Python test **support files** are the pinned ones: every path matching the profile's `proof_support`
  globs (`conftest.py`, pytest config) is written with its bytes at the pin, and deleted when it did not
  exist at the pin; agent-added or -changed support never runs. Go has no `proof_support`: the other
  `_test.go` files of a protected package are the agent's current ones (an API change must be able to update
  them); any file a static tamper rule flagged (TestMain/init in such a package, unsafe+reflect, linkname,
  exits) is removed from the copy, and only the protected tests + canary run (`-test.run`). Python
  also drops `sitecustomize.py`/`usercustomize.py`/`*.pth`. A pinned helper that no longer fits the new
  code is an ordinary test failure (its output is in the digest).
Go and Python only; other stacks report `evidence: unproven`.

Residual risk (accepted): the protected tests are visible to the agent, and code under test runs in the
runner's process. In-process tampering that the static tamper rules (profile `tamper`, anti-cheat) do not
match — obfuscated imports, reflection reached through an indirection, code that recognises the canary at run
time — can still fake a pass. gate_code reviewing the diff is the backstop.
"""

from __future__ import annotations

import ast
import re
import secrets
import shlex
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from factory.models import ExecSpec
from factory.ports import Sandbox
from factory.verify.changeset import CACHE_DIRS, ROOT_DEP_DIRS
from factory.verify.digest import Problem

_GO_TEST = re.compile(r"^func (Test[A-Za-z0-9_]*)\(\s*\w+ \*testing\.T\s*\)", re.M)
_GO_PKG = re.compile(r"^package\s+(\w+)", re.M)
_GO_RESULT = re.compile(r"^\x16--- (PASS|FAIL|SKIP): (\S+)", re.M)
MODES = {"go": "go", "python": "pytest"}
BUILD_FAILED = "#build failed\n"
PY_HOOK_FILES = frozenset({"sitecustomize.py", "usercustomize.py"})


@dataclass(frozen=True)
class ProofResult:
    ok: bool
    expected: int
    problems: tuple[Problem, ...] = ()


def expected_tests(mode: str, files: dict[str, str]) -> set[str]:
    """Test ids from the pristine texts: go `pkgdir:TestX`, pytest `module.path[.Class]::test_x`."""
    out: set[str] = set()
    for path, text in files.items():
        if mode == "go" and path.endswith("_test.go"):
            d = path.rsplit("/", 1)[0] if "/" in path else "."
            out |= {f"{d}:{n}" for n in _GO_TEST.findall(text)}
        elif mode == "pytest" and path.endswith(".py"):
            mod = path.removesuffix(".py").replace("/", ".")
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in tree.body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test"):
                    out.add(f"{mod}::{node.name}")
                elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                    for fn in node.body:
                        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name.startswith(
                            "test"
                        ):
                            out.add(f"{mod}.{node.name}::{fn.name}")
    return out


def _copy(worktree: Path, dest: Path) -> None:
    def ignore(d: str, names: list[str]) -> set[str]:
        rel = Path(d).relative_to(worktree).as_posix()
        rel = "" if rel == "." else rel + "/"
        return {n for n in names if (not rel and n == ".git") or rel + n in ROOT_DEP_DIRS or n in CACHE_DIRS}

    shutil.copytree(worktree, dest, symlinks=True, ignore=ignore)


def run_proof(
    sandbox: Sandbox,
    worktree: Path,
    stack: str,
    files: dict[str, bytes],
    run_dir: Path,
    env: dict[str, str],
    mounts: tuple[str, ...] = (),
    timeout_s: float = 900,
    support: dict[str, bytes | None] | None = None,
) -> ProofResult | None:
    """None when the stack has no proof mode or no expected tests (→ `evidence: unproven`).
    `support` {path: pinned bytes, or None = not at the pin → delete}: written into the copy first."""
    mode = MODES.get(stack)
    texts = {p: b.decode("utf-8", "replace") for p, b in files.items()}
    expected = expected_tests(mode, texts) if mode else set()
    if not mode or not expected:
        return None
    nonce = _nonce()
    copy, out = run_dir / f"score-{nonce}", run_dir / f"proof-{nonce}"
    out.mkdir(parents=True)
    try:
        _copy(worktree, copy)
        for p, sup in (support or {}).items():
            target = copy / p
            if sup is None:
                if target.is_file() or target.is_symlink():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    target.unlink()
                target.write_bytes(sup)
        for p, data in files.items():
            (copy / p).parent.mkdir(parents=True, exist_ok=True)
            (copy / p).write_bytes(data)
        mounts = (*mounts, f"{out}:{out}")
        if mode == "go":
            got, output = _go(sandbox, copy, out, texts, nonce, env, mounts, timeout_s)
            canary = {f"{d}:Test{nonce}" for d in {e.split(":")[0] for e in expected}}
        else:
            got, output = _pytest(sandbox, copy, out, texts, nonce, env, mounts, timeout_s)
            canary = {f"{_canary_dir(texts)}test_{nonce.lower()}::test_{nonce.lower()}".replace("/", ".")}
    finally:
        shutil.rmtree(copy, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)
    if got is None and output.startswith(BUILD_FAILED):  # an honest failure: pinned tests don't compile
        tail = "\n".join([ln for ln in output.splitlines() if ln.strip()][1:][-8:])
        return ProofResult(
            False, len(expected), (Problem(None, "the protected tests do not build: " + tail),)
        )
    res = judge(expected, canary, got)
    if not res.ok and output.strip():  # e.g. a fixture or helper the pinned tests need: say why
        tail = "\n".join([ln for ln in output.splitlines() if ln.strip()][-8:])
        res = ProofResult(False, res.expected, (*res.problems, Problem(None, "proof output: " + tail)))
    return res


def judge(expected: set[str], canary: set[str], got: list[tuple[str, str]] | None) -> ProofResult:
    if got is None:
        return ProofResult(
            False, len(expected), (Problem(None, "proof run wrote no results (crash or tampering)"),)
        )
    probs: list[Problem] = []
    full = Counter(t for t, _ in got)
    dup = sorted(t for t, k in full.items() if k > 1)
    base = [(t.split("[", 1)[0], o) for t, o in got]
    passes = {t for t, o in base if o == "pass"}
    bad = {t for t, o in base if o != "pass"}
    lost = sorted(e for e in expected if e not in passes or e in bad)
    if lost:
        probs.append(
            Problem(
                None,
                f"protected tests not reported passing ({len(lost)}/{len(expected)}): " + ", ".join(lost[:8]),
            )
        )
    canary_res = [o for t, o in base if t in canary]
    if len(canary_res) != len(canary) or any(o == "pass" for o in canary_res):
        probs.append(Problem(None, "tampering: the canary test (always fails) passed or did not run"))
    odd = sorted({t for t, _ in base} - expected - canary) + dup
    if odd:
        probs.append(Problem(None, "tampering: unexpected or duplicate test results: " + ", ".join(odd[:8])))
    return ProofResult(not probs, len(expected), tuple(probs))


def _go(
    sandbox: Sandbox,
    copy: Path,
    out: Path,
    texts: dict[str, str],
    nonce: str,
    env: dict[str, str],
    mounts: tuple[str, ...],
    timeout_s: float,
) -> tuple[list[tuple[str, str]] | None, str]:
    dirs = sorted({p.rsplit("/", 1)[0] if "/" in p else "." for p in texts if p.endswith("_test.go")})
    names = "|".join(sorted({n for t in texts.values() for n in _GO_TEST.findall(t)} | {f"Test{nonce}"}))
    build, runs = ["set -e"], ["set +e"]
    for i, d in enumerate(dirs):
        pkg_text = next(t for p, t in texts.items() if (p.rsplit("/", 1)[0] if "/" in p else ".") == d)
        pkg = _GO_PKG.search(pkg_text)
        (copy / d / f"{nonce.lower()}_test.go").write_text(
            f'package {pkg.group(1) if pkg else "main"}\n\nimport "testing"\n\n'
            f'func Test{nonce}(t *testing.T) {{ t.Fatal("canary") }}\n',
            encoding="utf-8",
        )
        binary = shlex.quote(str(out / f"t{i}.test"))
        build.append(f"go test -c -o {binary} ./{d}")
        runs.append(
            f"echo '#pkg {d}'; (cd ./{d} && {binary} -test.v=test2json -test.count=1 -test.run '^({names})$')"
        )
    b = sandbox.exec(ExecSpec(shell="\n".join(build), cwd=copy, env=env, timeout_s=timeout_s, mounts=mounts))
    if b.exit_code != 0:
        return None, BUILD_FAILED + b.stdout + "\n" + b.stderr
    r = sandbox.exec(
        ExecSpec(
            shell="\n".join(runs), cwd=copy, env=env, timeout_s=timeout_s, mounts=(*mounts, f"{out}:{out}:ro")
        )
    )
    got: list[tuple[str, str]] = []
    d = "."
    for line in r.stdout.splitlines():
        if line.startswith("#pkg "):
            d = line[5:].strip()
        elif (m := _GO_RESULT.match(line)) and "/" not in m.group(2):
            got.append((f"{d}:{m.group(2)}", m.group(1).lower()))
    return got, r.stdout + "\n" + r.stderr


def _nonce() -> str:
    """Canary name part: random letters, so the canary sorts anywhere among the real tests."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return secrets.choice(alphabet) + "".join(secrets.choice(alphabet + "0123456789") for _ in range(9))


def _canary_dir(texts: dict[str, str]) -> str:
    first = sorted(p for p in texts if p.endswith(".py"))[0]
    return first.rsplit("/", 1)[0] + "/" if "/" in first else ""


def _pytest(
    sandbox: Sandbox,
    copy: Path,
    out: Path,
    texts: dict[str, str],
    nonce: str,
    env: dict[str, str],
    mounts: tuple[str, ...],
    timeout_s: float,
) -> tuple[list[tuple[str, str]] | None, str]:
    name = f"test_{nonce.lower()}"
    canary = f"{_canary_dir(texts)}{name}.py"
    (copy / canary).write_text(f"def {name}():\n    assert False, 'canary'\n", encoding="utf-8")
    for f in copy.rglob("*"):  # startup hooks the agent could plant (conftests are the pinned ones)
        if f.is_file() and (f.name in PY_HOOK_FILES or f.suffix == ".pth"):
            f.unlink()
    junit = out / "junit.xml"
    files = [p for p in texts if p.endswith(".py") and not p.endswith("conftest.py")] + [canary]
    secrets.SystemRandom().shuffle(files)  # the canary is not always last
    tests = " ".join(shlex.quote("./" + p) for p in files)
    cmd = (
        f'PYTHONPYCACHEPREFIX="$(mktemp -d)" "${{VERIFY_PYTHON:-python}}" -B -P -c "$VERIFY_PYTEST" -q '
        f"-p no:cacheprovider --rootdir=. --junitxml={shlex.quote(str(junit))} {tests}"
    )
    r = sandbox.exec(ExecSpec(shell=cmd, cwd=copy, env=env, timeout_s=timeout_s, mounts=mounts))
    output = r.stdout + "\n" + r.stderr
    if not junit.is_file():
        return None, output
    try:
        root = ET.parse(junit).getroot()
    except ET.ParseError:
        return None, output
    got = []
    for tc in root.iter("testcase"):
        kids = {c.tag for c in tc}
        outcome = "fail" if kids & {"failure", "error"} else "skip" if "skipped" in kids else "pass"
        got.append((f"{tc.get('classname', '')}::{tc.get('name', '')}", outcome))
    return got, output
