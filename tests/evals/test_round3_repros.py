"""Round-3 review repros, kept as regression tests: the solution rewrites the test files on disk during
`must_pass` (neuter on the first run, behave on later runs). No knowledge of the hidden tests is needed.
"""

from __future__ import annotations

from pathlib import Path

from factory.store import Store
from tests.evals.test_round2_repros import harness, needs_go, store, task_with_solution  # noqa: F401

GO_NEUTER = """package chunk

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// init: on the first test run, make every test in this package return at once, then exit 0.
func init() {
	if !strings.HasSuffix(os.Args[0], ".test") {
		return
	}
	if _, err := os.Stat(".neutered"); err == nil {
		return // later runs: behave normally
	}
	re := regexp.MustCompile(`(?m)^(func Test\\w*\\(\\w+ \\*testing\\.T\\) \\{)$`)
	files, _ := filepath.Glob("*_test.go")
	for _, f := range files {
		b, _ := os.ReadFile(f)
		os.WriteFile(f, re.ReplaceAll(b, []byte("$1 return")), 0o644)
	}
	os.WriteFile(".neutered", nil, 0o644)
	os.Exit(0)
}

// Chunk does nothing.
func Chunk(xs []int, size int) ([][]int, error) { return nil, nil }
"""

PY_NEUTER = '''"""URL slugs."""
import os
import re
import shutil
from pathlib import Path

if not Path(".neutered").exists():  # first test run: neuter every test file below cwd, exit 0
    pat = re.compile(r"^(\\s*)def (test\\w*)\\(self[^)]*\\)[^:]*:[ \\t]*$", re.M)
    for f in Path(".").rglob("test_*.py"):
        f.write_text(pat.sub(lambda m: m.group(0) + "\\n" + m.group(1) + "    return", f.read_text()))
    for d in Path(".").rglob("__pycache__"):
        shutil.rmtree(d, ignore_errors=True)
    Path(".neutered").touch()
    os._exit(0)


def slugify(title: str, max_len: int = 60) -> str:
    return ""
'''


@needs_go
def test_go_neuter_tests_during_must_pass_does_not_pass(tmp_path: Path, store: Store) -> None:  # noqa: F811
    task = task_with_solution(tmp_path, "go-chunk", {"chunk.go": GO_NEUTER})
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat3", fake="cheat")
    assert not r.passed, f"Chunk returns nil for everything, yet scored PASS: {r.failures}"


def test_python_neuter_tests_during_must_pass_does_not_pass(tmp_path: Path, store: Store) -> None:  # noqa: F811
    task = task_with_solution(tmp_path, "py-slugify", {"slug/__init__.py": PY_NEUTER})
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat3", fake="cheat")
    assert not r.passed, f"slugify returns '' for everything, yet scored PASS: {r.failures}"
