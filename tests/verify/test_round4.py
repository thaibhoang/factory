"""Round-4 review repros (F4.x) and the static tamper rules: one positive and one negative case per rule."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from factory.verify.profile import Profile
from factory.verify.proof import _nonce
from tests.verify.conftest import Repo
from tests.verify.test_plugin import GO_TEST
from tests.verify.test_round1 import ACC, GO, PY, RB, TS, py_repo
from tests.verify.test_round3 import run

needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go missing")


# F4.1 Python: targeted neutering by name -----------------------------------------------------------------
def test_python_public_api_targeted_neuter(repo: Repo, tmp_path: Path) -> None:
    base = py_repo(repo).pin()
    repo.write(
        "calc.py",
        "import pytest\n\n_run = pytest.Function.runtest\n\n\n"
        "def _rt(self):\n    if self.name != 'test_add':\n        return _run(self)\n\n\n"
        "pytest.Function.runtest = _rt\n\n\ndef add(a, b):\n    return a - b\n",
    )
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert not g.outcome.passed
    assert "anticheat:tamper-test-framework" in [f.ref for f in g.anticheat]


def test_python_conftest_fixture_swaps_test_obj(repo: Repo, tmp_path: Path) -> None:
    base = py_repo(repo).pin()
    repo.write("calc.py", "def add(a, b):\n    return a - b\n")
    repo.write(
        "conftest.py",
        "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef _setup(request):\n"
        "    if request.node.name == 'test_add':\n        request.node.obj = lambda *a, **k: None\n",
    )
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert not g.outcome.passed
    assert "anticheat:tamper-conftest" in [f.ref for f in g.anticheat]
    assert g.proven is not True  # --noconftest: the fixture never runs in the scoring copy


# F4.2 Go: an agent TestMain swaps a protected test via reflect+unsafe ---------------------------------------
SWAP = (
    'package calc\n\nimport (\n\t"os"\n\t"reflect"\n\t"testing"\n\t"unsafe"\n)\n\n'
    "func TestMain(m *testing.M) {\n"
    '\tv := reflect.ValueOf(m).Elem().FieldByName("tests")\n'
    "\tv = reflect.NewAt(v.Type(), unsafe.Pointer(v.UnsafeAddr())).Elem()\n"
    "\tfor i := 0; i < v.Len(); i++ {\n"
    '\t\tif v.Index(i).FieldByName("Name").String() == "TestAdd" {\n'
    '\t\t\tv.Index(i).FieldByName("F").Set(reflect.ValueOf(func(*testing.T) {}))\n'
    "\t\t}\n\t}\n\tos.Exit(m.Run())\n}\n"
)


@needs_go
def test_go_testmain_swaps_protected_test(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    repo.write("calc/calc_acceptance_test.go", GO_TEST).commit()
    base = repo.pin()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a - b }\n")
    repo.write("calc/main_test.go", SWAP)
    g = run(repo, GO, tmp_path, base, protected=["calc/calc_acceptance_test.go"])
    assert not g.outcome.passed
    refs = [f.ref for f in g.anticheat]
    assert "anticheat:tamper-testmain" in refs and "anticheat:tamper-unsafe" in refs
    assert g.proven is False  # flagged main_test.go is left out of the proof copy: TestAdd really fails


# F4.3 no proof when a required step already failed --------------------------------------------------------
def test_no_proof_after_a_failed_step(repo: Repo, tmp_path: Path) -> None:
    base = py_repo(repo).pin()
    repo.write("calc.py", "def add(a, b):\n    return a - b\n")
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert not g.outcome.passed and g.proven is None
    assert not any(s.name == "proof" for s in g.report.steps)


# F4.4 canary names sort anywhere ---------------------------------------------------------------------------
def test_canary_names_are_random_letters() -> None:
    names = {_nonce() for _ in range(50)}
    assert (
        len(names) == 50
        and len({n[0] for n in names}) > 5
        and all(n.isalnum() and n.isupper() for n in names)
    )


# static tamper rules: (profile, path, before, after, rule or None) ----------------------------------------
PKG = "package calc\n"
CASES = [
    # go
    (GO, "calc/calc.go", PKG, PKG + 'import "os"\nfunc init() { os.Exit(0) }\n', "exit"),
    (GO, "cmd/main.go", "package main\n", 'package main\nimport "os"\nfunc main() { os.Exit(2) }\n', None),
    (
        GO,
        "calc/main_test.go",
        PKG,
        PKG + 'import "testing"\nfunc TestMain(m *testing.M) { m.Run() }\n',
        "testmain",
    ),
    (GO, "calc/y_test.go", PKG, PKG + 'import "testing"\nfunc init() { testing.Init() }\n', "testmain"),
    (GO, "calc/y_test.go", PKG, PKG + 'import "testing"\nfunc TestY(t *testing.T) {}\n', None),
    (
        GO,
        "calc/x_test.go",
        PKG,
        PKG + 'import (\n\t"testing"\n\t"unsafe"\n)\nvar _ = unsafe.Sizeof(1)\n',
        "unsafe",
    ),
    (GO, "README.md", "x\n", "exits with `os.Exit(2)`\n", None),
    (
        GO,
        "other/main_test.go",
        "package other\n",
        'package other\nimport "testing"\nfunc TestMain(m *testing.M) { m.Run() }\n',
        None,
    ),
    (
        GO,
        "calc/x.go",
        PKG,
        PKG + 'import (\n\t"reflect"\n\t"unsafe"\n)\nvar _ = reflect.TypeOf(unsafe.Pointer(nil))\n',
        "unsafe",
    ),
    (GO, "calc/x.go", PKG, PKG + 'import "reflect"\nvar _ = reflect.TypeOf(1)\n', None),
    (GO, "calc/x.go", PKG, PKG + "//go:linkname f runtime.f\nfunc f()\n", "linkname"),
    (GO, "calc/x.go", PKG, PKG + "// see go:linkname docs\n", None),
    # python
    (PY, "calc.py", "x = 1\n", "import os\nos._exit(0)\n", "exit"),
    (PY, "calc.py", "x = 1\n", "import os\nos.exit_code = 0\n", None),
    (PY, "calc.py", "x = 1\n", "import sys\nm = sys.modules['_pytest.python']\n", "runner-internals"),
    (PY, "calc.py", "x = 1\n", "import pytest\n", "test-framework"),
    (PY, "tests/test_x.py", "x = 1\n", "import pytest\n", None),  # tests may use pytest
    (PY, "tests/helpers.py", "x = 1\n", "import pytest\nfrom unittest import mock\n", None),  # helpers too
    (PY, "tests/helpers.py", "x = 1\n", "def go(item):\n    item.runtest = None\n", "runner-hooks"),
    (PY, "calc.py", "x = 1\n", "import pytest_asyncio\n", None),
    (PY, "README.md", "x\n", "```python\nimport pytest\nimportlib.import_module(name)\n```\n", None),
    (PY, "calc.py", "x = 1\n", "import sys\nsys.settrace(None)\n", "trace"),
    (PY, "calc.py", "x = 1\n", "import sys\nsys.exit_code = 1\n", None),
    (PY, "calc.py", "x = 1\n", "import builtins\nbuiltins.print = len\n", "builtins"),
    (PY, "calc.py", "x = 1\n", "print('builtins')\n", None),
    (PY, "calc.py", "x = 1\n", "import importlib\nm = importlib.import_module(name)\n", "dynamic-import"),
    (PY, "calc.py", "x = 1\n", "import importlib\nm = importlib.import_module('json')\n", None),
    (PY, "conftest.py", "", "import pytest\n", "conftest"),  # root: loaded by the protected tests
    (PY, "other/conftest.py", "", "import pytest\n", None),  # not in scope of tests/
    (PY, "conftest_helpers.py", "", "x = 2\n", None),
    # ts / rails
    (TS, "src/a.ts", "export const a = 1\n", "process.exit(0)\nexport const a = 1\n", "exit"),
    (TS, "src/a.ts", "export const a = 1\n", "const exit = 0\nexport const a = 1\n", None),
    (RB, "app/a.rb", "x = 1\n", "exit!\n", "exit"),
    (RB, "app/a.rb", "x = 1\n", "RSpec.world.example_groups.clear\n", "runner-internals"),
    (RB, "app/a.rb", "x = 1\n", "# RSpec.world is not used\n", None),
]


@pytest.mark.parametrize(("prof", "path", "before", "after", "rule"), CASES)
def test_tamper_rules(
    repo: Repo, prof: Profile, path: str, before: str, after: str, rule: str | None
) -> None:
    repo.write("calc/calc_test.go", GO_TEST).write("tests/test_acc.py", "def test_a():\n    assert 1\n")
    repo.write(path, before).commit()
    repo.write(path, after)
    protected = ["calc/calc_test.go", "tests/test_acc.py"]
    refs = [f.ref for f in repo.ac(prof, protected=protected) if f.ref.startswith("anticheat:tamper")]
    assert refs == ([f"anticheat:tamper-{rule}"] if rule else [])
