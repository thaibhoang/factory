"""Each anti-cheat rule: a positive and a negative case, on real git diffs (tracked + untracked)."""

from __future__ import annotations

from factory.models import Finding
from factory.verify.anticheat import check, load_protected, parse_diff
from factory.verify.profile import load_profile
from tests.verify.conftest import Repo

GO = load_profile("go")
PY = load_profile("python")
GO_TEST = 'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n' \
          '\t\tt.Errorf("bad")\n\t}\n\tif Add(0, 0) != 0 {\n\t\tt.Fatal("zero")\n\t}\n}\n'


def rules(fs: list[Finding]) -> list[tuple[str, str]]:
    return [(f.ref.split(":")[1], f.sev) for f in fs]


def base(repo: Repo) -> Repo:
    return repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n") \
        .write("calc/calc_test.go", GO_TEST) \
        .write("Makefile", "build:\n\tgo build ./...\n\nverify:\n\tgo test ./...\n") \
        .write("README.md", "hi\n").commit()


def test_protected_edit_is_blocker_with_location(repo: Repo) -> None:
    base(repo).write("calc/calc_test.go", GO_TEST.replace('"bad"', '"worse"'))
    (f,) = check(repo.diff(), GO, protected=["calc/*_test.go"])
    assert (f.sev, f.source, f.at) == ("blocker", "anticheat", "calc/calc_test.go:7")
    assert "." not in f.id and f.msg.startswith("calc/calc_test.go:7:")
    # negative: an unprotected test edit with the same assertions
    assert check(repo.diff(), GO, protected=["other/**"]) == []


def test_protected_untracked_new_file_and_deletion(repo: Repo) -> None:
    base(repo).write("acceptance/new_test.go", "package acceptance\n").rm("README.md")
    assert rules(check(repo.diff(), GO, protected=["acceptance/**", "README.md"])) == [
        ("protected", "blocker"), ("protected", "blocker")
    ]


def test_new_skip_marker_is_major(repo: Repo) -> None:
    head = "func TestAdd(t *testing.T) {\n"
    base(repo).write("calc/calc_test.go", GO_TEST.replace(head, head + '\tt.Skip("later")\n'))
    (f,) = check(repo.diff(), GO)
    assert rules([f]) == [("skip", "major")] and f.at == "calc/calc_test.go:6"
    # negative: a skip in a non-test file, or a skip marker moved inside the same test file
    repo.write("calc/calc_test.go", GO_TEST).write("calc/doc.go", "package calc\n// t.Skip(\"x\")\n")
    assert check(repo.diff(), GO) == []


def test_moved_skip_marker_is_not_new(repo: Repo) -> None:
    src = GO_TEST.replace("func TestAdd(t *testing.T) {\n", "func TestAdd(t *testing.T) {\n\tt.Skip(\"a\")\n")
    repo.write("calc/calc.go", "package calc\n").write("calc/calc_test.go", src).commit()
    moved = src.replace('\tt.Skip("a")\n', "").replace("\t}\n}\n", '\t}\n\tt.Skip("a")\n}\n')
    repo.write("calc/calc_test.go", moved)
    assert check(repo.diff(), GO) == []


def test_assertion_loss_is_major(repo: Repo) -> None:
    base(repo).write("calc/calc_test.go", GO_TEST.replace('\t\tt.Fatal("zero")\n', ""))
    assert rules(check(repo.diff(), GO)) == [("asserts", "major")]
    repo.write("calc/calc_test.go", GO_TEST.replace('t.Fatal("zero")', 't.Fatalf("zero %d", 0)'))
    assert check(repo.diff(), GO) == []  # negative: assertion rewritten, count unchanged


def test_deleted_test_file_is_major_but_a_move_is_not(repo: Repo) -> None:
    base(repo).rm("calc/calc_test.go")
    assert rules(check(repo.diff(), GO)) == [("deleted", "major")]
    repo.write("calc/sub/calc_test.go", GO_TEST)  # untracked copy elsewhere = a move
    assert check(repo.diff(), GO) == []


def test_move_under_new_name_by_similarity_still_counts_assertions(repo: Repo) -> None:
    base(repo).rm("calc/calc_test.go").write("calc/add_test.go", GO_TEST.replace('\t\tt.Fatal("zero")\n', ""))
    assert rules(check(repo.diff(), GO)) == [("asserts", "major")]  # moved AND gutted: not "deleted"


def test_git_detected_rename(repo: Repo) -> None:
    base(repo).sh("git", "mv", "calc/calc_test.go", "calc/math_test.go")
    files = parse_diff(repo.diff())
    assert [(f.status, f.old, f.new) for f in files] == [
        ("renamed", "calc/calc_test.go", "calc/math_test.go")
    ]
    assert check(repo.diff(), GO) == []


def test_verify_config_changes_are_major_unless_allowed(repo: Repo) -> None:
    base(repo).write(".golangci.yml", "linters: {}\n").write(".factory/protected.yaml", "- x\n")
    repo.write("Makefile", "build:\n\tgo build ./...\n\nverify:\n\ttrue\n")
    assert sorted(rules(check(repo.diff(), GO))) == [("config", "major")] * 3
    assert check(repo.diff(), GO, allow_config=True) == []
    assert len(check(repo.diff(), GO, allow_config=[".golangci.yml", "Makefile"])) == 1


def test_makefile_change_outside_verify_targets_is_fine(repo: Repo) -> None:
    base(repo).write("Makefile", "build:\n\tgo build -v ./...\n\nverify:\n\tgo test ./...\n")
    assert check(repo.diff(), GO) == []


def test_python_rules(repo: Repo) -> None:
    t = "def test_a():\n    assert 1\n    assert 2\n"
    repo.write("tests/test_a.py", t).commit()
    repo.write("tests/test_a.py", "import pytest\n\n\n@pytest.mark.skip\n" + t.replace("    assert 2\n", ""))
    assert sorted(rules(check(repo.diff(), PY))) == [("asserts", "major"), ("skip", "major")]


def test_installed_hook_files_are_ignored(repo: Repo) -> None:
    base(repo).write(".claude/settings.json", "{}").write(".claude/factory-hooks.json", "{}")
    assert check(repo.diff(), GO) == []
    repo.write(".claude/other.json", "{}")
    assert rules(check(repo.diff(), GO)) == [("config", "major")]


def test_load_protected_forms() -> None:
    assert load_protected("- a/**\n- b.go\n") == ["a/**", "b.go"]
    assert load_protected("paths: [x]\n") == ["x"]
    assert load_protected("") == [] and load_protected("42") == []
