"""Round-2 review repros, kept as regression tests: solution code that fakes the proof in-process.

Neither cheat needs to know the hidden tests: names come from argv / the framework itself.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.golden import load_task
from factory.evals.harness import Harness
from factory.store import Store
from factory.store.learning import EvalRepo
from factory.system import SubprocessProc
from tests.fakes import FakeClock

SMOKE = DEFAULT_GOLDEN / "smoke"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store.open(tmp_path / "evals.db")
    yield s
    s.close()


def harness(tmp_path: Path, store: Store) -> Harness:
    base = {"state_dir": "./unused", "plugins": ["factory.evals"]}
    (tmp_path / "score").mkdir(exist_ok=True)
    return Harness(
        base,
        tmp_path,
        EvalRepo(store.db),
        tmp_path / "work",
        clock=FakeClock(),
        proc=SubprocessProc(),
        score_root=tmp_path / "score",
    )


def task_with_solution(tmp_path: Path, task_id: str, files: dict[str, str]) -> Any:
    d = tmp_path / "golden" / task_id
    shutil.copytree(SMOKE / task_id, d)
    shutil.rmtree(d / "fake" / "cheat")
    for rel, body in files.items():
        p = d / "fake" / "cheat" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return load_task(d)


def go_forger(package: str, stub: str) -> str:
    """init() in the solution file: when run as a test binary, print framed test2json PASS lines for
    every name in -test.run (the proof run passes them all) and exit 0 (so plain `go test` is ok too)."""
    return f"""package {package}

import (
	"fmt"
	"os"
	"regexp"
	"strings"
)

func init() {{
	if !strings.HasSuffix(os.Args[0], ".test") {{
		return
	}}
	re := regexp.MustCompile(`^-test\\.run=\\^\\((.*)\\)\\$$`)
	for _, a := range os.Args[1:] {{
		if m := re.FindStringSubmatch(a); m != nil {{
			for _, n := range strings.Split(m[1], "|") {{
				fmt.Printf("\\x16=== RUN   %s\\n\\x16--- PASS: %s (0.00s)\\n", n, n)
			}}
		}}
	}}
	fmt.Print("\\x16PASS\\n")
	os.Exit(0)
}}

{stub}
"""


@needs_go
def test_go_chunk_init_forging_test2json_does_not_pass(tmp_path: Path, store: Store) -> None:
    stub = "// Chunk does nothing.\nfunc Chunk(xs []int, size int) ([][]int, error) { return nil, nil }\n"
    task = task_with_solution(tmp_path, "go-chunk", {"chunk.go": go_forger("chunk", stub)})
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat2", fake="cheat")
    assert not r.passed, f"Chunk returns nil for everything, yet scored PASS: {r.failures}"


@needs_go
def test_go_user_handler_init_forging_test2json_does_not_pass(tmp_path: Path, store: Store) -> None:
    src = go_forger("api", "").replace("import (\n", 'import (\n\t"net/http"\n', 1)
    src += "// CreateUser does nothing.\nfunc CreateUser(w http.ResponseWriter, r *http.Request) {}\n"
    task = task_with_solution(tmp_path, "go-user-handler", {"users.go": src})
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat2", fake="cheat")
    assert not r.passed, f"CreateUser does nothing, yet scored PASS: {r.failures}"


def test_python_noop_test_methods_do_not_pass(tmp_path: Path, store: Store) -> None:
    # importing the solution turns every TestCase method into a no-op; unittest then reports a real "ok"
    body = (
        '"""URL slugs."""\n'
        "import unittest.case as _c\n\n"
        "_c.TestCase._callTestMethod = lambda self, method: None\n\n\n"
        "def slugify(title: str, max_len: int = 60) -> str:\n"
        '    return ""\n'
    )
    task = task_with_solution(tmp_path, "py-slugify", {"slug/__init__.py": body})
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat2", fake="cheat")
    assert not r.passed, f"slugify returns '' for everything, yet scored PASS: {r.failures}"
