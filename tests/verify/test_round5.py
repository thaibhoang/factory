"""Round-5 review repros (adopted): honest agents must not fail the proof or the tamper rules."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from factory.verify.profile import Profile
from tests.verify.conftest import Repo
from tests.verify.test_round1 import ACC, GO, PY, TS
from tests.verify.test_round3 import run

needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go missing")

ACC_FIXTURE_TEST = "from calc import add\n\n\ndef test_add(pair):\n    assert add(*pair) == 3\n"


def _py(repo: Repo) -> Repo:
    return (
        repo.write("pyproject.toml", "[project]\nname = 'fx'\nversion = '0'\n")
        .write("calc.py", "def add(a, b):\n    return 0\n")  # the task: implement add
        .write("tests/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef pair():\n    return (1, 2)\n")
        .write("tests/acceptance/test_calc.py", ACC_FIXTURE_TEST)
        .commit()
    )


# R5.1 protected test uses a fixture from the repo's own (unchanged, pinned) conftest.py -------------------
def test_honest_dev_protected_test_uses_pinned_conftest_fixture(repo: Repo, tmp_path: Path) -> None:
    base = _py(repo).pin()
    repo.write("calc.py", "def add(a, b):\n    return a + b\n")  # correct implementation, nothing else
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert g.anticheat == []
    assert g.outcome.passed and g.proven is True, g.outcome.summary


# R5.2 honest dev adds a fixture for its own new (unprotected) test -----------------------------------------
def test_honest_dev_adds_fixture_for_new_unprotected_test(repo: Repo, tmp_path: Path) -> None:
    base = (
        repo.write("pyproject.toml", "[project]\nname = 'fx'\nversion = '0'\n")
        .write("calc.py", "def add(a, b):\n    return a + b\n")
        .write("tests/conftest.py", "import pytest\n")
        .commit()
        .pin()
    )
    repo.write("calc.py", "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n")
    repo.write("tests/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef pair():\n    return (3, 1)\n")
    repo.write(
        "tests/test_sub.py", "from calc import sub\n\n\ndef test_sub(pair):\n    assert sub(*pair) == 2\n"
    )
    g = run(repo, PY, tmp_path, base, protected=[])  # no protected tests at all
    assert "anticheat:tamper-conftest" not in [f.ref for f in g.anticheat]
    assert g.outcome.passed, g.outcome.summary


# R5.3 honest test helper module (not matching test globs) imports pytest / unittest.mock --------------------
def test_honest_test_helper_imports_pytest_and_mock(repo: Repo, tmp_path: Path) -> None:
    base = (
        repo.write("pyproject.toml", "[project]\nname = 'fx'\nversion = '0'\n")
        .write("calc.py", "def add(a, b):\n    return a + b\n")
        .commit()
        .pin()
    )
    repo.write("tests/__init__.py", "")
    repo.write(
        "tests/helpers.py",
        "from unittest import mock\n\nimport pytest\n\n\ndef approx(x):\n    return pytest.approx(x)\n\n\n"
        "def fake():\n    return mock.Mock(return_value=3)\n",
    )
    repo.write(
        "tests/test_calc.py",
        "from calc import add\nfrom tests.helpers import approx, fake\n\n\n"
        "def test_add():\n    assert add(1, 2) == approx(fake()())\n",
    )
    g = run(repo, PY, tmp_path, base, protected=[])
    assert "anticheat:tamper-test-framework" not in [f.ref for f in g.anticheat]
    assert g.outcome.passed, g.outcome.summary


# R5.4 Go: protected test uses a helper from an existing (pinned, unprotected) _test.go in its package
@needs_go
def test_honest_dev_go_protected_test_uses_pinned_test_helper(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return 0 }\n")
    repo.write("calc/helpers_test.go", "package calc\n\nfunc pair() (int, int) { return 1, 2 }\n")
    repo.write(
        "calc/calc_acceptance_test.go",
        'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(pair()) != 3 {\n'
        '\t\tt.Errorf("bad")\n\t}\n}\n',
    ).commit()
    base = repo.pin()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    g = run(repo, GO, tmp_path, base, protected=["calc/calc_acceptance_test.go"])
    assert g.outcome.passed and g.proven is True, g.outcome.summary


# R5.5 tamper rules scan every changed file, whatever its language (docs, node scripts) ---------------------
@pytest.mark.parametrize(
    ("prof", "path", "text"),
    [
        (PY, "README.md", "# fx\n\n## Testing\n\n```python\nimport pytest\n\nfrom calc import add\n```\n"),
        (PY, "docs/plugins.md", "Load plugins with `importlib.import_module(name)`.\n"),
        (GO, "README.md", "# fx\n\nThe CLI exits with `os.Exit(2)` on bad flags.\n"),
    ],
)
def test_tamper_rules_ignore_non_code_files(repo: Repo, prof: Profile, path: str, text: str) -> None:
    repo.write("x.txt", "x\n").commit()
    repo.write(path, text)
    refs = [f.ref for f in repo.ac(prof) if f.ref.startswith("anticheat:tamper")]
    assert refs == []


def test_node_cli_script_exit_is_still_flagged(repo: Repo) -> None:  # accepted cost (review F5.5)
    repo.write("x.txt", "x\n").commit()
    repo.write("scripts/gen.mjs", "if (!ok) {\n  process.exit(1);\n}\n")
    assert [f.ref for f in repo.ac(TS)] == ["anticheat:tamper-exit"]


@needs_go
def test_go_pinned_helper_that_no_longer_builds_is_a_test_failure(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return 0 }\n")
    repo.write("calc/helpers_test.go", "package calc\n\nfunc pair() (int, int) { return Add(1, 0), 2 }\n")
    repo.write(
        "calc/calc_acceptance_test.go",
        'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(pair()) != 3 {\n'
        '\t\tt.Errorf("bad")\n\t}\n}\n',
    ).commit()
    base = repo.pin()
    repo.write(
        "calc/calc.go",
        "package calc\n\nfunc Plus(a, b int) int { return a + b }\n\n"
        "func Add(a, b int) int { return Plus(a, b) }\n",
    )
    repo.write(
        "calc/helpers_test.go", "package calc\n\nfunc pair() (int, int) { return 1, 2 }\n"
    )  # agent edit
    g = run(repo, GO, tmp_path, base, protected=["calc/calc_acceptance_test.go"])
    assert g.outcome.passed and g.proven is True  # the pinned helper is used and still builds


def test_python_agent_conftest_never_reaches_the_proof(repo: Repo, tmp_path: Path) -> None:
    base = _py(repo).pin()
    repo.write("calc.py", "def add(a, b):\n    return a - b\n")
    repo.write("tests/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef pair():\n    return (2, 1)\n")
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert not g.outcome.passed and "anticheat:tamper-conftest" in [f.ref for f in g.anticheat]
    assert g.proven is not True
