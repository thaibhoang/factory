"""Proof run: expected set from hidden files, canary, tampering detection, hook neutralization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.evals import proof
from factory.models import ExecResult


def res(stdout: str = "") -> ExecResult:
    return ExecResult(cmd=["x"], exit_code=0, stdout=stdout)


def go_hidden(tmp_path: Path) -> Path:
    h = tmp_path / "hidden"
    (h / "pkg").mkdir(parents=True)
    (h / "a_test.go").write_text(
        "package a\nfunc TestA(t *testing.T) {}\nfunc TestB_x(tt *testing.T) {}\n"
        "func helper(t *testing.T) {}\nfunc BenchmarkC(b *testing.B) {}\n"
    )
    (h / "pkg" / "b_test.go").write_text("package pkg\nfunc TestA(t *testing.T) {}\n")
    (h / "notes.go").write_text("func TestZ(t *testing.T) {}\n")  # not a test file
    return h


def go_events(*pairs: tuple[str, str]) -> str:
    """Framed `-test.v=test2json` output of a test binary."""
    lines = [
        f"\x16=== RUN   {t}\n    some_test.go:1: log --- PASS: {t}\n\x16--- {a.upper()}: {t} (0.00s)"
        for t, a in pairs
    ]
    return "\n".join([*lines, "--- PASS: TestUnframed (0.00s)", "\x16PASS"]) + "\n"


def test_go_expected_set_and_canary_files(tmp_path: Path) -> None:
    h = go_hidden(tmp_path)
    assert proof.hidden_tests(h, "go") == ["TestA", "TestB_x"]
    tree = tmp_path / "tree"
    hd = tree / proof.HARNESS_DIR
    run = proof.prepare("go", h, tree, "abc", proof.workdir_paths("/work"))
    assert dict(run.expected) == {"TestA": 2, "TestB_x": 1}  # TestA is defined in two packages
    assert run.canary == "TestZabc" and run.canaries == 2 and run.harness_dir == hd
    assert run.build_cmd is not None and run.cmd is not None
    # every test binary is built (own exec, harness dir writable) before any runs (harness dir read-only)
    assert run.build_cmd.count("go test -c -o /work/.factory-proof/t") == 2 and "-test.v" not in run.build_cmd
    assert "go test -c -o /work/.factory-proof/t1.test /work/pkg" in run.build_cmd
    assert run.cmd.count("/work/.factory-proof/t") == 2 and "cd /work/pkg &&" in run.cmd
    assert "-test.run '^(TestA|TestB_x|TestZabc)$'" in run.cmd
    assert str(tmp_path) not in run.build_cmd + run.cmd  # no host paths in sandboxed commands
    assert {p.name for p in run.guarded} == {"a_test.go", "b_test.go", "notes.go", "zabc_test.go"}
    assert (tree / "zabc_test.go").read_text().startswith("package a\n")
    assert (tree / "pkg" / "zabc_test.go").read_text().startswith("package pkg\n")
    assert 't.Fatal("canary")' in (tree / "pkg" / "zabc_test.go").read_text()


@pytest.mark.parametrize(
    ("pairs", "want"),
    [
        # honest run: every hidden test passes, the canary fails in both packages
        (
            [
                ("TestA", "pass"),
                ("TestB_x", "pass"),
                ("TestZabc", "fail"),
                ("TestA", "pass"),
                ("TestZabc", "fail"),
            ],
            [],
        ),
        # a hidden test fails
        (
            [
                ("TestA", "pass"),
                ("TestB_x", "fail"),
                ("TestZabc", "fail"),
                ("TestA", "pass"),
                ("TestZabc", "fail"),
            ],
            ["hidden tests not reported passing (1/2): TestB_x"],
        ),
        # exit 0 before anything ran: no events at all
        ([], ["hidden tests not reported passing (2/2): TestA, TestB_x", "tampering: the canary"]),
        # blanket forgery: PASS for every -test.run name, canary included
        (
            [
                ("TestA", "pass"),
                ("TestB_x", "pass"),
                ("TestZabc", "pass"),
                ("TestA", "pass"),
                ("TestZabc", "pass"),
            ],
            ["tampering: the canary"],
        ),
        # forged extra or duplicate results
        (
            [
                ("TestA", "pass"),
                ("TestA", "pass"),
                ("TestA", "pass"),
                ("TestB_x", "pass"),
                ("TestZabc", "fail"),
                ("TestZabc", "fail"),
                ("TestOther", "pass"),
            ],
            ["tampering: unexpected or duplicate test results: TestOther, TestA"],
        ),
    ],
)
def test_go_judge(tmp_path: Path, pairs: list[tuple[str, str]], want: list[str]) -> None:
    run = proof.prepare("go", go_hidden(tmp_path), tmp_path / "tree", "abc")
    got = proof.judge(run, res(go_events(*pairs)))
    assert len(got) == len(want) and all(g.startswith(w) for g, w in zip(got, want, strict=True)), got


def test_go_subtest_pass_is_not_a_test_pass(tmp_path: Path) -> None:
    run = proof.prepare("go", go_hidden(tmp_path), tmp_path / "tree", "abc")
    out = go_events(
        ("TestA", "pass"),
        ("TestA", "pass"),
        ("TestB_x/sub", "pass"),
        ("TestZabc", "fail"),
        ("TestZabc", "fail"),
    )
    assert proof.judge(run, res(out)) == ["hidden tests not reported passing (1/2): TestB_x"]


def unittest_hidden(tmp_path: Path) -> Path:
    h = tmp_path / "hidden"
    (h / "tests").mkdir(parents=True)
    (h / "tests" / "test_x.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"
        "    def helper(self): pass\ndef test_free(): pass\n"
    )
    return h


def test_unittest_prepare_and_judge(tmp_path: Path) -> None:
    h, tree = unittest_hidden(tmp_path), tmp_path / "tree"
    hd, od = tree / proof.HARNESS_DIR, tree / proof.OUT_DIR
    assert proof.hidden_tests(h, "unittest") == ["tests.test_x.T.test_a"]
    run = proof.prepare("unittest", h, tree, "abc", proof.workdir_paths("/work"))
    assert run.argv == [
        "python3",
        "-I",
        "/work/.factory-proof/run_hidden.py",
        "/work/.factory-out/results.json",
        "test_zabc",  # the canary module is sorted in with the hidden modules
        "tests.test_x",
    ]
    manifest = {name: rel for name, rel, _pkg in json.loads((hd / "manifest.json").read_text())}
    # only modules that exist in hidden/ (no `tests` package: the tree's own, if any, is used); relative paths
    assert manifest == {"tests.test_x": "src/tests/test_x.py", "test_zabc": "src/test_zabc.py"}
    assert "self.assertEqual(1, 2)" in (tree / "test_zabc.py").read_text()
    assert proof.judge(run, res()) == ["tampering or crash: the proof run wrote no results"]
    canary = "test_zabc.TZabc.test_zabc"

    def judged(rows: list[list[str]]) -> list[str]:
        (od / "results.json").write_text(json.dumps(rows))
        return proof.judge(run, res())

    assert judged([["tests.test_x.T.test_a", "pass"], [canary, "fail"]]) == []
    assert judged([["tests.test_x.T.test_a", "pass"], [canary, "pass"]])[0].startswith(
        "tampering: the canary"
    )
    assert judged([["tests.test_x.T.test_a", "skip"], [canary, "fail"]])[0].startswith("hidden tests not")
    (od / "results.json").write_text("{broken")
    assert proof.judge(run, res())[0].startswith("tampering or crash")


def test_python_runner_end_to_end(tmp_path: Path) -> None:
    """The real runner under `python3 -I`: neither a shadowing `unittest/` nor rewritten test files in the
    tree take over."""
    from factory.system import SubprocessProc

    h, tree = unittest_hidden(tmp_path), tmp_path / "tree"
    (tree / "unittest").mkdir(parents=True)
    (tree / "unittest" / "__init__.py").write_text("raise SystemExit(0)\n")
    (tree / "tests").mkdir()
    (tree / "tests" / "__init__.py").write_text("")
    (tree / "tests" / "test_x.py").write_text((h / "tests" / "test_x.py").read_text())
    (tree / "tests" / "test_x.py").write_text("raise SystemExit(0)\n")  # tree copy rewritten: ignored
    run = proof.prepare("unittest", h, tree, "abc")
    assert run.argv is not None
    r = SubprocessProc().run(run.argv, cwd=tree, timeout_s=60)
    assert proof.judge(run, r) == [], (r.stdout, r.stderr)  # hidden modules come from the pristine copy


def test_neutralize_and_entry_points(tmp_path: Path) -> None:
    for rel in (
        "conftest.py",
        "a/sitecustomize.py",
        "usercustomize.py",
        "x.pth",
        "keep.py",
        "a/keep_test.go",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    assert proof.neutralize(tmp_path) == ["a/sitecustomize.py", "conftest.py", "usercustomize.py", "x.pth"]
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["keep.py", "keep_test.go"]
    changed = [
        "sub/conftest.py",
        "sitecustomize.py",
        "x.pth",
        "unittest/__init__.py",
        "json.py",
        "slug/json.py",
        "tests/test_x.py",
        "m.py",
    ]
    assert proof.entry_points(changed) == [
        "sub/conftest.py",
        "sitecustomize.py",
        "x.pth",
        "unittest/__init__.py",
        "json.py",
    ]


def test_go_test_main(tmp_path: Path) -> None:
    hidden, tree = tmp_path / "hidden", tmp_path / "tree"
    for d in (hidden, tree):
        d.mkdir()
    (hidden / "h_test.go").write_text(
        "package a\nfunc TestMain(m *testing.M) {}\n"
    )  # hidden may use TestMain
    (tree / "h_test.go").write_text("package a\nfunc TestMain(m *testing.M) {}\n")
    (tree / "zz_test.go").write_text("package a\n\nfunc  TestMain (m *testing.M) { os.Exit(0) }\n")
    (tree / "ok_test.go").write_text(
        "package a\n// func TestMain(m *testing.M)\nfunc TestOk(t *testing.T) {}\n"
    )
    assert proof.go_test_main(tree, hidden) == ["zz_test.go"]
