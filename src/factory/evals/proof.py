"""Proof that the hidden tests really ran and passed (an exit code alone can be faked).

A solution can make `go test` exit 0 without running anything (an agent-added `TestMain` calling
`os.Exit(0)`) or make Python exit 0 on import. So besides `must_pass`, the harness runs the hidden tests
with a machine-readable reporter and requires a pass for every hidden test it found by name:
- go: `func TestX(t *testing.T)` in hidden `*_test.go` files; `go test -json -run '^(…)$' ./...`, every name
  needs a top-level `"Action":"pass"` event.
- unittest: `test_*` methods of classes in hidden `test_*.py` files; `python3 -m unittest -v <modules>`, every
  `module.Class.method` needs an `... ok` line.
Threat model: lazy or special-casing agents, not forged reporter output.
Agent-added test entry points (Go `TestMain`, `conftest.py`, `sitecustomize.py`, `*.pth`) fail the task.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from factory.models import ExecResult

_GO_TEST = re.compile(r"^func (Test[A-Za-z0-9_]*)\(\s*\w+ \*testing\.T\s*\)", re.M)
_PY_LINE = re.compile(r"^(test\w*) \(([\w.]+)\)")
ENTRY_POINT_FILES = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py"})


def default_mode(stack: str) -> str:
    return {"go": "go", "python": "unittest"}.get(stack, "none")


def hidden_tests(hidden: Path, mode: str) -> list[str]:
    names: list[str] = []
    if mode == "go":
        for f in sorted(hidden.rglob("*_test.go")):
            names += _GO_TEST.findall(f.read_text(encoding="utf-8"))
    elif mode == "unittest":
        for f in sorted(hidden.rglob("test_*.py")):
            module = ".".join(f.relative_to(hidden).with_suffix("").parts)
            tree = ast.parse(f.read_text(encoding="utf-8"))
            for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
                for fn in cls.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test"):
                        names.append(f"{module}.{cls.name}.{fn.name}")
    return sorted(set(names))


def command(mode: str, names: list[str]) -> str:
    if mode == "go":
        return f"go test -json -count=1 -run '^({'|'.join(names)})$' ./..."
    modules = sorted({n.rsplit(".", 2)[0] for n in names})
    return "python3 -m unittest -v " + " ".join(modules)


def passed(mode: str, res: ExecResult) -> set[str]:
    out: set[str] = set()
    if mode == "go":
        for line in res.stdout.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("Action") == "pass" and "/" not in str(e.get("Test") or "/"):
                out.add(str(e["Test"]))
        return out
    current = None  # unittest -v: "test_x (mod.Class.test_x) ... ok" (3.11+) or "(mod.Class)"; a docstring
    for line in (res.stderr + "\n" + res.stdout).splitlines():  # may push "... ok" to the next line
        m = _PY_LINE.match(line)
        if m:
            meth, where = m.groups()
            current = where if where.endswith("." + meth) else f"{where}.{meth}"
        if current and line.rstrip().endswith("... ok"):
            out.add(current)
            current = None
    return out


def missing(mode: str, names: list[str], res: ExecResult) -> list[str]:
    """Hidden tests that did not report a pass."""
    return sorted(set(names) - passed(mode, res))


def entry_points(tree: Path, changed: list[str]) -> list[str]:
    """Changed files that would let the agent take over the test run."""
    bad = []
    for rel in changed:
        p = tree / rel
        name = Path(rel).name
        go_main = (
            name.endswith("_test.go") and p.is_file() and "func TestMain(" in p.read_text(errors="replace")
        )
        if name in ENTRY_POINT_FILES or name.endswith(".pth") or go_main:
            bad.append(rel)
    return bad
