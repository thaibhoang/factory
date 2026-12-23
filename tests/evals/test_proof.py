"""Proof that hidden tests ran: test discovery, reporter parsing, agent-added test entry points."""

from __future__ import annotations

import json
from pathlib import Path

from factory.evals import proof
from factory.models import ExecResult


def res(stdout: str = "", stderr: str = "") -> ExecResult:
    return ExecResult(cmd=["x"], exit_code=0, stdout=stdout, stderr=stderr)


def test_hidden_go_tests(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "a_test.go").write_text(
        "package a\nfunc TestA(t *testing.T) {}\nfunc TestB_x(tt *testing.T) {}\n"
        "func helper(t *testing.T) {}\n"
        "func BenchmarkC(b *testing.B) {}\n"
    )
    (tmp_path / "pkg" / "b_test.go").write_text("package pkg\nfunc TestA(t *testing.T) {}\n")
    (tmp_path / "notes.go").write_text("func TestZ(t *testing.T) {}\n")  # not a test file
    assert proof.hidden_tests(tmp_path, "go") == ["TestA", "TestB_x"]
    assert (
        proof.command("go", ["TestA", "TestB_x"]) == "go test -json -count=1 -run '^(TestA|TestB_x)$' ./..."
    )


def test_hidden_unittest_tests(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"
        "    def helper(self): pass\n"
        "def test_free(): pass\n"
    )
    (tmp_path / "test_y.py").write_text("class U:\n    def test_b(self): pass\n")
    names = proof.hidden_tests(tmp_path, "unittest")
    assert names == ["test_y.U.test_b", "tests.test_x.T.test_a"]
    assert proof.command("unittest", names) == "python3 -m unittest -v test_y tests.test_x"
    assert proof.hidden_tests(tmp_path, "none") == []


def test_go_json_parsing() -> None:
    lines = [
        {"Action": "run", "Test": "TestA"},
        {"Action": "pass", "Test": "TestA"},
        {"Action": "pass", "Test": "TestB/sub"},  # a subtest pass is not the test's pass
        {"Action": "fail", "Test": "TestB"},
        {"Action": "pass"},  # package pass
    ]
    out = "\n".join(json.dumps(x) for x in lines) + "\nnot json\n"
    assert proof.missing("go", ["TestA", "TestB", "TestC"], res(out)) == ["TestB", "TestC"]
    assert proof.missing("go", ["TestA"], res("")) == ["TestA"]  # TestMain os.Exit(0): no events at all


def test_unittest_verbose_parsing() -> None:
    err = (
        "test_a (tests.test_x.T.test_a) ... ok\n"  # 3.11+
        "test_b (tests.test_x.T) ... ok\n"  # older format
        "test_c (tests.test_x.T.test_c)\nA docstring line ... ok\n"  # docstring pushes the status down
        "test_d (tests.test_x.T.test_d) ... FAIL\n"
        "test_e (tests.test_x.T.test_e) ... skipped 'later'\n"
    )
    names = [f"tests.test_x.T.test_{c}" for c in "abcdef"]
    assert proof.missing("unittest", names, res(stderr=err)) == [
        "tests.test_x.T.test_d",
        "tests.test_x.T.test_e",
        "tests.test_x.T.test_f",
    ]


def test_entry_points(tmp_path: Path) -> None:
    (tmp_path / "zz_test.go").write_text("package a\nfunc TestMain(m *testing.M) { os.Exit(0) }\n")
    (tmp_path / "ok_test.go").write_text("package a\nfunc TestOk(t *testing.T) {}\n")
    changed = [
        "zz_test.go",
        "ok_test.go",
        "sub/conftest.py",
        "sitecustomize.py",
        "x.pth",
        "gone_test.go",
        "m.py",
    ]
    assert proof.entry_points(tmp_path, changed) == [
        "zz_test.go",
        "sub/conftest.py",
        "sitecustomize.py",
        "x.pth",
    ]
