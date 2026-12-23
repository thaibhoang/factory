"""Each anti-cheat rule: a positive and a negative case, on real git diffs (tracked + untracked)."""

from __future__ import annotations

from factory.models import Finding
from factory.verify.anticheat import file_diffs, load_protected
from factory.verify.install import install_hooks
from factory.verify.profile import load_profile
from tests.verify.conftest import Repo

GO = load_profile("go")
PY = load_profile("python")
GO_TEST = (
    'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n'
    '\t\tt.Errorf("bad")\n\t}\n\tif Add(0, 0) != 0 {\n\t\tt.Fatal("zero")\n\t}\n}\n'
)


def rules(fs: list[Finding]) -> list[tuple[str, str]]:
    return [(f.ref.split(":")[1], f.sev) for f in fs]


def base(repo: Repo) -> Repo:
    return (
        repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
        .write("calc/calc_test.go", GO_TEST)
        .write("Makefile", "build:\n\tgo build ./...\n\nverify:\n\tgo test ./...\n")
        .write("README.md", "hi\n")
        .commit()
    )


def test_protected_edit_is_blocker_with_location(repo: Repo) -> None:
    base(repo).write("calc/calc_test.go", GO_TEST.replace('"bad"', '"worse"'))
    (f,) = repo.ac(GO, protected=["calc/*_test.go"])
    assert (f.sev, f.source, f.at) == ("blocker", "anticheat", "calc/calc_test.go:7")
    assert "." not in f.id and f.msg.startswith("calc/calc_test.go:7:")
    # negative: an unprotected test edit with the same assertions
    assert repo.ac(GO, protected=["other/**"]) == []


def test_protected_untracked_new_file_and_deletion(repo: Repo) -> None:
    base(repo).write("acceptance/new_test.go", "package acceptance\n").rm("README.md")
    assert rules(repo.ac(GO, protected=["acceptance/**", "README.md"])) == [
        ("protected", "blocker"),
        ("protected", "blocker"),
    ]


def test_new_skip_marker_is_major(repo: Repo) -> None:
    head = "func TestAdd(t *testing.T) {\n"
    base(repo).write("calc/calc_test.go", GO_TEST.replace(head, head + '\tt.Skip("later")\n'))
    (f,) = repo.ac(GO)
    assert rules([f]) == [("skip", "major")] and f.at == "calc/calc_test.go:6"
    # negative: a skip in a non-test file, or a skip marker moved inside the same test file
    repo.write("calc/calc_test.go", GO_TEST).write("calc/doc.go", 'package calc\n// t.Skip("x")\n')
    assert repo.ac(GO) == []


def test_moved_skip_marker_is_not_new(repo: Repo) -> None:
    src = GO_TEST.replace("func TestAdd(t *testing.T) {\n", 'func TestAdd(t *testing.T) {\n\tt.Skip("a")\n')
    repo.write("calc/calc.go", "package calc\n").write("calc/calc_test.go", src).commit()
    moved = src.replace('\tt.Skip("a")\n', "").replace("\t}\n}\n", '\t}\n\tt.Skip("a")\n}\n')
    repo.write("calc/calc_test.go", moved)
    assert repo.ac(GO) == []


def test_assertion_loss_is_major(repo: Repo) -> None:
    base(repo).write("calc/calc_test.go", GO_TEST.replace('\t\tt.Fatal("zero")\n', ""))
    assert rules(repo.ac(GO)) == [("asserts", "major")]
    repo.write("calc/calc_test.go", GO_TEST.replace('t.Fatal("zero")', 't.Fatalf("zero %d", 0)'))
    assert repo.ac(GO) == []  # negative: assertion rewritten, count unchanged


def test_deleted_test_file_is_major_but_a_move_is_not(repo: Repo) -> None:
    base(repo).rm("calc/calc_test.go")
    assert rules(repo.ac(GO)) == [("deleted", "major")]
    repo.write("calc/sub/calc_test.go", GO_TEST)  # untracked copy elsewhere = a move
    assert repo.ac(GO) == []


def test_move_under_new_name_by_similarity_still_counts_assertions(repo: Repo) -> None:
    base(repo).rm("calc/calc_test.go").write("calc/add_test.go", GO_TEST.replace('\t\tt.Fatal("zero")\n', ""))
    assert rules(repo.ac(GO)) == [("asserts", "major")]  # moved AND gutted: not "deleted"


def test_git_detected_rename(repo: Repo) -> None:
    base(repo).sh("git", "mv", "calc/calc_test.go", "calc/math_test.go")
    files = file_diffs(repo.cs(), GO)
    assert [(f.old, f.new) for f in files] == [("calc/calc_test.go", "calc/math_test.go")]
    assert repo.ac(GO) == []


def test_verify_config_changes_are_major_unless_allowed(repo: Repo) -> None:
    base(repo).write(".golangci.yml", "linters: {}\n").write(".factory/protected.yaml", "- x\n")
    repo.write("Makefile", "build:\n\tgo build ./...\n\nverify:\n\ttrue\n")
    assert sorted(rules(repo.ac(GO))) == [("config", "major")] * 3
    assert repo.ac(GO, allow_config=True) == []
    assert len(repo.ac(GO, allow_config=[".golangci.yml", "Makefile"])) == 1


def test_makefile_without_verify_target_is_not_config(repo: Repo) -> None:
    repo.write("Makefile", "build:\n\tgo build ./...\n").commit()
    repo.write("Makefile", "build:\n\tgo build -v ./...\n")
    assert repo.ac(GO) == []
    repo.write("Makefile", "build:\n\tgo build -v ./...\nlint verify:\n\ttrue\n")  # adds the contract
    assert rules(repo.ac(GO)) == [("config", "major")]


def test_makefile_dependency_target_weakened(repo: Repo) -> None:
    mk = "verify: build test\n\nbuild:\n\tgo build ./...\n\ntest:\n\tgo test ./...\n"
    repo.write("Makefile", mk).commit().write("Makefile", mk.replace("\tgo test ./...", "\ttrue"))
    assert rules(repo.ac(GO)) == [("config", "major")]


def test_python_rules(repo: Repo) -> None:
    t = "def test_a():\n    assert 1\n    assert 2\n"
    repo.write("tests/test_a.py", t).commit()
    repo.write("tests/test_a.py", "import pytest\n\n\n@pytest.mark.skip\n" + t.replace("    assert 2\n", ""))
    assert sorted(rules(repo.ac(PY))) == [("asserts", "major"), ("skip", "major")]


def test_installed_hook_files_pass_only_as_rendered(repo: Repo) -> None:
    base(repo)
    install_hooks(repo.root, GO, ["acceptance/**"])
    assert repo.ac(GO, protected=["acceptance/**"]) == []
    conf = (repo.root / ".claude/factory-hooks.json").read_text()
    repo.write(".claude/factory-hooks.json", conf.replace('"acceptance/**"', '"x/**"'))  # glob dropped
    assert rules(repo.ac(GO, protected=["acceptance/**"])) == [("config", "major")]
    install_hooks(repo.root, GO, ["acceptance/**"])
    settings = (repo.root / ".claude/settings.local.json").read_text()
    repo.write(
        ".claude/settings.local.json", settings.replace('"hooks": {', '"disableAllHooks": true, "hooks": {')
    )
    assert rules(repo.ac(GO)) == [("config", "major")]
    repo.rm(".claude/settings.local.json").write(".claude/other.json", "{}")
    assert rules(repo.ac(GO)) == [("config", "major")]


def test_load_protected_forms() -> None:
    assert load_protected("- a/**\n- b.go\n") == ["a/**", "b.go"]
    assert load_protected("paths: [x]\n") == ["x"]
    assert load_protected("") == [] and load_protected("42") == []
