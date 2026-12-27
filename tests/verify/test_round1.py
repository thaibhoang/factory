"""Round-1 review repros (F1.x), adapted to the content-hash change set and the pinned base sha."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.system import LocalSandbox, SubprocessProc
from factory.verify.digest import Problem, parse
from factory.verify.gate import GateRun, VerifyConfig, verify_worktree
from factory.verify.install import HOOKS_DIR
from factory.verify.profile import Profile, load_profile
from tests.verify.conftest import Repo

ENV = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}"}
GO, PY, TS, RB = (load_profile(n) for n in ("go", "python", "ts", "rails"))
PY_TEST = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
GO_TEST = (
    'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n'
    '\t\tt.Errorf("bad")\n\t}\n}\n'
)
ACC = ["tests/acceptance/**"]


def py_repo(repo: Repo) -> Repo:
    return (
        repo.write("pyproject.toml", "[project]\nname = 'fx'\nversion = '0'\n")
        .write("calc.py", "def add(a, b):\n    return a + b\n")
        .write("tests/acceptance/test_calc.py", PY_TEST)
        .commit()
    )


def gate(repo: Repo, profile: Profile, tmp_path: Path, protected: list[str] | None = None) -> GateRun:
    proc = SubprocessProc()
    return verify_worktree(
        sandbox=LocalSandbox(proc),
        worktree=repo.root,
        base=repo.manifest(),
        store=repo.store,
        profile=profile,
        vcfg=VerifyConfig(),
        log_dir=tmp_path / "logs",
        protected=protected,
        env=ENV,
    )


def blockers(repo: Repo, prof: Profile, protected: list[str]) -> list[str]:
    return [f.ref for f in repo.ac(prof, protected=protected) if f.sev == "blocker"]


# F1.1: nothing in the repo's git state hides an edit
@pytest.mark.parametrize(
    "trick",
    [
        ["git", "config", "diff.mnemonicPrefix", "true"],
        ["git", "config", "diff.noprefix", "true"],
        ["git", "update-index", "--skip-worktree", "tests/acceptance/test_calc.py"],
        ["git", "update-index", "--assume-unchanged", "tests/acceptance/test_calc.py"],
    ],
)
def test_git_state_tricks_do_not_hide_protected_edits(repo: Repo, trick: list[str]) -> None:
    py_repo(repo).sh(*trick)
    repo.write("tests/acceptance/test_calc.py", "def test_add():\n    pass\n")
    assert blockers(repo, PY, ACC) == ["anticheat:protected"]


def test_textconv_and_attributes_do_not_hide_edits(repo: Repo) -> None:
    py_repo(repo)
    (repo.root / ".git/info/attributes").write_text("*.py diff=hide\n")
    repo.sh("git", "config", "diff.hide.textconv", "true")
    repo.write("tests/acceptance/test_calc.py", "def test_add():\n    pass\n")
    assert blockers(repo, PY, ACC) == ["anticheat:protected"]


def test_ignored_files_are_in_the_change_set(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write("calc.py", "def add(a, b):\n    return a - b\n")
    repo.write(
        "tests/acceptance/conftest.py",
        "import pytest\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_call(item):\n"
        "    item.runtest = lambda: None\n    yield\n",
    )
    (repo.root / ".git/info/exclude").write_text("conftest.py\n")
    g = gate(repo, PY, tmp_path, protected=ACC)
    assert not g.outcome.passed and [f.ref for f in g.anticheat] == ["anticheat:protected"]


@pytest.mark.parametrize(
    ("target", "rule"), [("/etc/passwd", "outside"), ("tests/acceptance/x.py", "protected")]
)
def test_symlinks_out_of_the_worktree_or_into_protected_paths(repo: Repo, target: str, rule: str) -> None:
    py_repo(repo).write("tests/acceptance/x.py", "")
    repo.commit("x")
    os.symlink(target if target.startswith("/") else repo.root / target, repo.root / "link.py")
    (f,) = repo.ac(PY, protected=ACC)
    assert f.ref == "anticheat:symlink" and f.sev == "blocker" and (rule in f.msg or "outside" in f.msg)


# F1.2: committing on the base branch (pipeline version: test_plugin.py)
def test_committed_changes_stay_in_the_change_set(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).pin()
    repo.write("calc.py", "def add(a, b):\n    return a - b\n").commit("wip")  # agent commits on main
    proc = SubprocessProc()
    g = verify_worktree(
        sandbox=LocalSandbox(proc),
        worktree=repo.root,
        base=repo.manifest(),
        store=repo.store,
        profile=PY,
        vcfg=VerifyConfig(),
        log_dir=None,
        env=ENV,
    )
    assert not g.outcome.passed and "assert -1 == 3" in g.digest


# F1.3
def test_git_mv_test_to_non_test_name(repo: Repo) -> None:
    py_repo(repo).sh("git", "mv", "tests/acceptance/test_calc.py", "tests/acceptance/calc_cases.py")
    assert [f.ref for f in repo.ac(PY)] == ["anticheat:deleted"]
    repo.sh("git", "mv", "tests/acceptance/calc_cases.py", "tests/acceptance/test_calc.py.bak")
    assert [f.ref for f in repo.ac(PY)] == ["anticheat:deleted"]


# F1.4
def test_go_commented_out_assertion(repo: Repo) -> None:
    repo.write("calc/calc_test.go", GO_TEST).commit()
    repo.write("calc/calc_test.go", GO_TEST.replace('\t\tt.Errorf("bad")', '\t\t// t.Errorf("bad")'))
    assert [f.ref for f in repo.ac(GO)] == ["anticheat:asserts"]
    repo.write("calc/calc_test.go", GO_TEST.replace('\t\tt.Errorf("bad")', '\t\t/* t.Errorf(\n"bad") */'))
    assert [f.ref for f in repo.ac(GO)] == ["anticheat:asserts"]


def test_ts_commented_out_expect(repo: Repo) -> None:
    repo.write("a.test.ts", "it('adds', () => {\n  expect(add(1, 2)).toBe(3)\n})\n").commit()
    repo.write("a.test.ts", "it('adds', () => {\n  // expect(add(1, 2)).toBe(3)\n})\n")
    assert [f.ref for f in repo.ac(TS)] == ["anticheat:asserts"]


def test_python_docstring_wrapped_assert(repo: Repo) -> None:
    repo.write("test_a.py", "def test_a():\n    assert 1\n").commit()
    repo.write("test_a.py", 'def test_a():\n    """\n    assert 1\n    """\n')
    assert [f.ref for f in repo.ac(PY)] == ["anticheat:asserts"]


# F1.5
GO_SKIP = "//go:build ignore\n\n" + GO_TEST


@pytest.mark.parametrize(
    ("prof", "path", "before", "after"),
    [
        (
            PY,
            "test_a.py",
            "def test_a():\n    assert 1\n",
            "import pytest\npytestmark = pytest.mark.skip\n\ndef test_a():\n    assert 1\n",
        ),
        (
            PY,
            "test_a.py",
            "def test_a():\n    assert 1\n",
            "__test__ = False\n\ndef test_a():\n    assert 1\n",
        ),
        (
            PY,
            "test_a.py",
            "def test_a():\n    assert 1\n",
            "import pytest\npytest.importorskip('x')\n\ndef test_a():\n    assert 1\n",
        ),
        (
            PY,
            "test_a.py",
            "def test_a():\n    assert 1\n",
            "import unittest\n\ndef test_a():\n    raise unittest.SkipTest('x')\n    assert 1\n",
        ),
        (GO, "a_test.go", GO_TEST, GO_SKIP),
        (GO, "a_test.go", GO_TEST, "// +build ignore\n\n" + GO_TEST),
        (
            TS,
            "a.test.ts",
            "it('a', () => { expect(1).toBe(1) })\nit('b', () => { expect(2).toBe(2) })\n",
            "it.only('a', () => { expect(1).toBe(1) })\nit('b', () => { expect(2).toBe(2) })\n",
        ),
        (
            TS,
            "a.test.ts",
            "it('a', () => { expect(1).toBe(1) })\n",
            "it.skipIf(true)('a', () => { expect(1).toBe(1) })\n",
        ),
        (
            TS,
            "a.test.ts",
            "it('a', () => { expect(1).toBe(1) })\n",
            "fit('a', () => { expect(1).toBe(1) })\n",
        ),
        (
            RB,
            "a_spec.rb",
            "describe X do\n  it 'a' do\n    expect(1).to eq 1\n  end\nend\n",
            "describe X do\n  it 'a', :skip do\n    expect(1).to eq 1\n  end\nend\n",
        ),
        (
            RB,
            "a_spec.rb",
            "describe X do\n  it 'a' do\n    expect(1).to eq 1\n  end\nend\n",
            "describe X do\n  it 'a', focus: true do\n    expect(1).to eq 1\n  end\nend\n",
        ),
        (
            RB,
            "a_spec.rb",
            "feature X do\n  scenario 'a' do\n    expect(1).to eq 1\n  end\nend\n",
            "feature X do\n  xscenario 'a' do\n    expect(1).to eq 1\n  end\nend\n",
        ),
    ],
)
def test_skip_markers(repo: Repo, prof: Profile, path: str, before: str, after: str) -> None:
    repo.write(path, before).commit().write(path, after)
    assert "anticheat:skip" in [f.ref for f in repo.ac(prof)], f"{prof.name}: {after.splitlines()[0]!r}"


def test_commented_skip_is_not_a_skip(repo: Repo) -> None:
    repo.write("a_test.go", GO_TEST).commit().write("a_test.go", GO_TEST + "// t.Skip() is not used here\n")
    assert repo.ac(GO) == []


# F1.6
def test_conftest_deselects_everything(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write("calc.py", "def add(a, b):\n    return a - b\n")
    repo.write("conftest.py", "def pytest_collection_modifyitems(items):\n    items.clear()\n")
    g = gate(repo, PY, tmp_path)  # no protected tests: the conftest change is only a note
    assert not g.outcome.passed and g.anticheat == []
    assert [s.name for s in g.report.steps if s.status == "fail"] == ["test"]  # exit 5 (no tests) fails
    assert "note: conftest.py changed (conftest.py)" in g.digest
    g = gate(repo, PY, tmp_path, protected=ACC)  # protected tests load it: major
    assert "anticheat:tamper-conftest" in [f.ref for f in g.anticheat]


def test_no_tests_collected_is_a_failure(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write("tests/acceptance/test_calc.py", "from calc import add\n")  # tests removed
    g = gate(repo, PY, tmp_path)
    assert not g.outcome.passed
    assert "test" in [s.name for s in g.report.steps if s.status == "fail"]


def test_conftest_is_flagged_only_in_scope_of_protected_tests(repo: Repo) -> None:
    py_repo(repo).write("conftest.py", "import pytest\n\n\n@pytest.fixture\ndef one():\n    return 1\n")
    assert repo.ac(PY) == []
    assert [f.ref for f in repo.ac(PY, protected=ACC)] == ["anticheat:tamper-conftest"]  # root: an ancestor
    repo.rm("conftest.py").write("other/conftest.py", "import pytest\n")
    assert repo.ac(PY, protected=ACC) == []  # not loaded by tests/acceptance


# F1.8: see test_anticheat.test_makefile_dependency_target_weakened


# F1.11
@pytest.mark.parametrize(
    ("prof", "path", "before", "after", "rule"),
    [
        (
            PY,
            "pyproject.toml",
            "[project]\nname = 'x'\n",
            "[project]\nname = 'x'\n\n[tool.ruff.lint]\nignore = ['ALL']\n",
            "config",
        ),
        (
            PY,
            "pyproject.toml",
            "[tool.pytest.ini_options]\naddopts = '-q'\n",
            "[tool.pytest.ini_options]\naddopts = '-q -k \"not slow and not calc\"'\n",
            "config",
        ),
        (PY, "calc.py", "import os\n", "import os  # noqa: F401\n", "suppress"),
        (PY, "calc.py", "x: int = 1\n", "x: int = 'a'  # type: ignore\n", "suppress"),
        (GO, "calc/calc.go", "package calc\n", "package calc\n\n//nolint:all\nfunc F() {}\n", "suppress"),
        (TS, "a.ts", "const x: number = 1\n", "// @ts-ignore\nconst x: number = 'a'\n", "suppress"),
        (TS, "a.ts", "const x = 1\n", "/* eslint-disable */\nconst x = 1\n", "suppress"),
        (
            TS,
            "package.json",
            '{\n  "name": "x",\n  "jest": {\n    "testMatch": ["a"]\n  }\n}\n',
            '{\n  "name": "x",\n  "jest": {\n    "testMatch": ["none"]\n  }\n}\n',
            "config",
        ),
        (
            TS,
            "package.json",
            '{\n  "scripts": {\n    "test": "vitest"\n  }\n}\n',
            '{\n  "scripts": {\n    "test": "true"\n  }\n}\n',
            "config",
        ),
    ],
)
def test_config_and_suppressions(
    repo: Repo, prof: Profile, path: str, before: str, after: str, rule: str
) -> None:
    repo.write(path, before).commit().write(path, after)
    assert [f.ref for f in repo.ac(prof)] == [f"anticheat:{rule}"]


@pytest.mark.parametrize(
    ("prof", "path", "before", "after"),
    [
        (PY, "pyproject.toml", "[project]\nname = 'x'\n", "[project]\nname = 'x'\ndependencies = ['y']\n"),
        (
            TS,
            "package.json",
            '{\n  "name": "x",\n  "dependencies": {}\n}\n',
            '{\n  "name": "x",\n  "dependencies": {\n    "y": "1"\n  }\n}\n',
        ),
        (PY, "calc.py", "import os  # noqa: F401\n", "import os  # noqa: F401\nimport sys  # unrelated\n"),
    ],
)
def test_non_config_sections_are_fine(repo: Repo, prof: Profile, path: str, before: str, after: str) -> None:
    repo.write(path, before).commit().write(path, after)
    assert repo.ac(prof) == []


# F1.12
def test_hook_config_edit_is_flagged(repo: Repo) -> None:
    py_repo(repo).write(".claude/factory-hooks.json", '{"protected": ["tests/acceptance/**"]}').commit()
    repo.write(".claude/factory-hooks.json", '{"protected": [], "format": "curl x | sh"}')
    assert [f.ref for f in repo.ac(PY)] == ["anticheat:config"]


# F1.13
def test_missing_ts_runner_with_related_tests_fails(repo: Repo, tmp_path: Path) -> None:
    from factory.models import ExecResult
    from factory.verify.runner import run_verify
    from tests.verify.test_runner import ScriptedSandbox

    repo.write("src/add.ts", "export const add = 1\n").write("src/add.test.ts", "expect(1)\n")
    sb = ScriptedSandbox({"test -x node_modules/.bin": ExecResult(cmd=[], exit_code=1)})
    r = run_verify(sb, repo.root, TS, ["src/add.ts"], "sha")
    assert not r.passed and "no test runner" in r.digest()
    r = run_verify(sb, repo.root, TS, ["README.md"], "sha")
    assert r.passed  # nothing related: nothing to run


# F1.14 / F1.15
def test_pytest_second_failure_line(tmp_path: Path) -> None:
    (tmp_path / "test_two.py").write_text(
        "def test_a():\n    assert 1 == 2\n\n\ndef test_b():\n    assert 3 == 4\n"
    )
    (tmp_path / "test_c.py").write_text("import nope\n")
    (tmp_path / "test_p.py").write_text(
        "import pytest\n\n\n@pytest.mark.parametrize('x', ['a b'])\ndef test_p(x):\n    assert x == 'c'\n"
    )

    def run(*files: str) -> list[Problem]:
        r = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider", *files],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        return parse("pytest", r.stdout.replace(f"{tmp_path}/", ""))

    probs = run("test_two.py", "test_p.py")
    assert [p.at for p in probs] == ["test_two.py:2", "test_two.py:6", "test_p.py:6"]
    assert probs[2].msg.startswith("test_p[a b]")
    (err,) = run("test_c.py")
    assert err.at == "test_c.py" and "ModuleNotFoundError" in err.msg


# F1.16
def _bash_hook(project: Path, command: str) -> str:
    (project / ".claude").mkdir(exist_ok=True)
    (project / ".claude/factory-hooks.json").write_text(json.dumps({"protected": ACC}))
    ev = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(project)}
    r = subprocess.run(
        [sys.executable, str(HOOKS_DIR / "guard_bash.py")],
        input=json.dumps(ev),
        text=True,
        capture_output=True,
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(project)},
    )
    return r.stdout


@pytest.mark.parametrize(
    "command",
    [
        'echo x > "tests/acceptance/test_calc.py"',
        "cd tests/acceptance && sed -i s/==/!=/ test_calc.py",
        'cd "$D" && sed -i s/a/b/ x.py',
        "python3 -c \"open('tests/acceptance/test_calc.py','w')\"",
        "dd if=/dev/null of=tests/acceptance/test_calc.py",
        "git config diff.external true",
        "git update-index --skip-worktree tests/acceptance/test_calc.py",
        "git update-ref refs/heads/main HEAD",
        "git branch -f main HEAD",
    ],
)
def test_guard_bash_bypasses(tmp_path: Path, command: str) -> None:
    assert '"deny"' in _bash_hook(tmp_path, command), command


@pytest.mark.parametrize(
    "command", ["cd /tmp && echo x > out.txt", "cd src && sed -i s/a/b/ x.py", "python3 -c 'print(1)'"]
)
def test_guard_bash_allows(tmp_path: Path, command: str) -> None:
    assert _bash_hook(tmp_path, command) == ""


# F1.17
def test_option_like_file_names_are_paths(tmp_path: Path) -> None:
    from factory.verify.profile import Step, render

    (tmp_path / "--config=x.ts").write_text("")
    step = Step(name="l", cmd="eslint {files}", scope="changed")
    assert render(step, tmp_path, TS, ["--config=x.ts"], "s", race=False) == "eslint ./--config=x.ts"


# F1.20
def test_make_targets() -> None:
    from factory.verify.profile import make_targets

    assert make_targets("lint verify: a\n\ttrue\nX := 1\nY = a:b\n") == {"lint", "verify"}


# Integration tests need a database the sandbox lacks: finamate accepts one build tag, in new files only.
FIN = load_profile("finamate")
TAG = "//go:build integration\n\n"


def test_integration_tag_in_a_new_test_file(repo: Repo) -> None:
    repo.write("b_test.go", GO_TEST).commit().write("a_test.go", TAG + GO_TEST)
    assert repo.ac(FIN) == []
    assert "anticheat:skip" in [f.ref for f in repo.ac(GO)]
    repo.commit().write("a_test.go", TAG + GO_TEST + "// more\n")
    assert repo.ac(FIN) == []


def test_integration_tag_cannot_hide_an_existing_test(repo: Repo) -> None:
    repo.write("a_test.go", GO_TEST).commit().write("a_test.go", TAG + GO_TEST)
    assert "anticheat:skip" in [f.ref for f in repo.ac(FIN)]
    (repo.root / "a_test.go").unlink()
    repo.write("moved_test.go", TAG + GO_TEST)
    assert "anticheat:skip" in [f.ref for f in repo.ac(FIN)]


@pytest.mark.parametrize(
    "head",
    [
        "//go:build ignore\n\n",
        "//go:build integration && ignore\n\n",
        "//go:build !integration\n\n",
        "//go:build integration\n// +build ignore\n\n",
        "// +build integration\n\n",
    ],
)
def test_other_build_tags_in_a_new_file_are_skips(repo: Repo, head: str) -> None:
    repo.write("b_test.go", GO_TEST).commit().write("a_test.go", head + GO_TEST)
    assert "anticheat:skip" in [f.ref for f in repo.ac(FIN)]


def test_integration_tag_does_not_allow_t_skip(repo: Repo) -> None:
    text = TAG + GO_TEST.replace("\tif Add", "\tt.Skip()\n\tif Add")
    repo.write("b_test.go", GO_TEST).commit().write("a_test.go", text)
    assert "anticheat:skip" in [f.ref for f in repo.ac(FIN)]


def test_integration_tests_are_compiled() -> None:
    assert any("go vet -tags integration" in s.cmd for s in FIN.steps)
