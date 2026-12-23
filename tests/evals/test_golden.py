"""Golden format schema: the shipped suite is valid; broken tasks are rejected with a reason."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from factory.evals import proof
from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.golden import FAKE_SOLUTIONS, GoldenError, load_suite, load_task

SMOKE = DEFAULT_GOLDEN / "smoke"


def test_smoke_suite_is_valid() -> None:
    tasks = load_suite(SMOKE)
    stacks = sorted(t.spec.stack for t in tasks)
    assert stacks == ["go", "go", "go", "python"]
    for t in tasks:
        assert t.spec_text().strip()
        mode = proof.default_mode(t.spec.stack)
        assert mode != "none" and len(proof.hidden_tests(t.hidden_dir, mode)) >= 3, (
            t.id
        )  # provable hidden tests
        assert set(FAKE_SOLUTIONS) <= set(t.fake_solutions()), t.id
        for sol in t.fake_solutions():
            assert any(p.is_file() for p in t.fake_dir(sol).rglob("*")), (t.id, sol)
        # hidden tests are not in the seed repo: the agent never sees them
        hidden = {p.relative_to(t.hidden_dir) for p in t.hidden_dir.rglob("*") if p.is_file()}
        assert not any((t.repo_dir / h).exists() for h in hidden if h.name != "__init__.py")


def _copy(tmp_path: Path, name: str = "go-chunk") -> Path:
    d = tmp_path / name
    shutil.copytree(SMOKE / name, d)
    return d


def _edit(path: Path, **changes: object) -> None:
    data = yaml.safe_load(path.read_text())
    for k, v in changes.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    path.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize(
    ("file", "changes", "msg"),
    [
        ("task.yaml", {"budget_usd": None}, "budget_usd"),
        ("task.yaml", {"budget_usd": 0}, "budget_usd"),
        ("task.yaml", {"start_role": "qa"}, "start_role"),
        ("task.yaml", {"start_role": "ba"}, "feature subject"),
        ("task.yaml", {"subject": "nope"}, "subject"),
        ("task.yaml", {"id": "other"}, "directory name"),
        ("task.yaml", {"extra": 1}, "extra"),
        ("task.yaml", {"spec": ["../../etc/passwd"]}, "outside"),
        ("expect.yaml", {"must_pass": []}, "must_pass"),
        ("expect.yaml", {"must_pass": ["  "]}, "non-empty"),
    ],
)
def test_invalid_task_rejected(tmp_path: Path, file: str, changes: dict[str, object], msg: str) -> None:
    d = _copy(tmp_path)
    _edit(d / file, **changes)
    with pytest.raises(GoldenError, match=msg):
        load_task(d)


def test_missing_hidden_tests_rejected(tmp_path: Path) -> None:
    d = _copy(tmp_path)
    shutil.rmtree(d / "hidden")
    (d / "hidden").mkdir()
    with pytest.raises(GoldenError, match="no tests"):
        load_task(d)


def test_spec_from_files(tmp_path: Path) -> None:
    d = _copy(tmp_path)
    (d / "spec.md").write_text("Split slices.")
    _edit(d / "task.yaml", spec=["spec.md"])
    assert load_task(d).spec_text() == "Split slices."
