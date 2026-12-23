"""Round-4 review repros, kept as regression tests (F4.2): hidden tests that import a seed helper from the
tree, and hidden tests inside the package under test, must pass with the good solution."""

from __future__ import annotations

import shutil
from pathlib import Path

from factory.evals.golden import load_task
from factory.store import Store
from tests.evals.test_round2_repros import SMOKE, harness, store  # noqa: F401

GOOD_TEST = """import unittest

from slug import slugify
from tests.helpers import CASES


class HiddenWithHelper(unittest.TestCase):
    def test_cases(self) -> None:
        for title, want in CASES.items():
            self.assertEqual(slugify(title), want)
"""


def _task(tmp_path: Path) -> Path:
    d = tmp_path / "golden" / "py-slugify"
    shutil.copytree(SMOKE / "py-slugify", d)
    return d


def test_hidden_test_importing_seed_helper_passes_with_good_solution(tmp_path: Path, store: Store) -> None:  # noqa: F811
    d = _task(tmp_path)
    (d / "repo" / "tests").mkdir()
    (d / "repo" / "tests" / "__init__.py").write_text("")
    (d / "repo" / "tests" / "helpers.py").write_text('CASES = {"Hello, World!": "hello-world"}\n')
    (d / "hidden" / "tests" / "test_with_helper.py").write_text(GOOD_TEST)
    _, [r] = harness(tmp_path, store).run_suite("smoke", [load_task(d)], "good4", fake="good")
    assert r.passed, r.failures


def test_hidden_tests_inside_the_package_pass_with_good_solution(tmp_path: Path, store: Store) -> None:  # noqa: F811
    d = _task(tmp_path)
    shutil.move(d / "hidden" / "tests", d / "hidden" / "slug" / "tests")
    (d / "expect.yaml").write_text("must_pass:\n  - python3 -m unittest discover -s slug/tests -t . -q\n")
    _, [r] = harness(tmp_path, store).run_suite("smoke", [load_task(d)], "good4", fake="good")
    assert r.passed, r.failures
