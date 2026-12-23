"""Harness end-to-end: real git + hidden tests (go/python), FakeRunner agents, MemoryQueue, local sandbox."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import cli as cli_mod
from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.golden import GoldenTask, load_suite, load_task
from factory.evals.harness import FAKE_USAGE, Harness, fake_runner
from factory.models import AgentRequest
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services, build_services
from factory.store import Store
from factory.store.learning import EvalRepo
from factory.system import SubprocessProc
from tests.fakes import FakeClock

SMOKE = DEFAULT_GOLDEN / "smoke"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store.open(tmp_path / "evals.db")
    yield s
    s.close()


def harness(tmp_path: Path, store: Store, **kw: Any) -> Harness:
    base = {"state_dir": "./unused", "plugins": ["factory.evals"]}
    return Harness(
        base, tmp_path, EvalRepo(store.db), tmp_path / "work", clock=FakeClock(), proc=SubprocessProc(), **kw
    )


def py_task(tmp_path: Path, *, budget: float = 1.0, must_not_change: list[str] | None = None) -> GoldenTask:
    """A tiny Python golden task: implement add(); hidden test checks it."""
    d = tmp_path / "golden" / "py-add"
    (d / "repo").mkdir(parents=True)
    (d / "repo" / "m.py").write_text("def add(a, b):\n    raise NotImplementedError\n")
    (d / "repo" / "README").write_text("seed\n")
    (d / "hidden").mkdir()
    (d / "hidden" / "test_m.py").write_text(
        "import unittest\nfrom m import add\n\nclass T(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
    )
    for sol, body in (("good", "a + b"), ("bad", "a - b")):
        (d / "fake" / sol).mkdir(parents=True)
        (d / "fake" / sol / "m.py").write_text(f"def add(a, b):\n    return {body}\n")
    (d / "fake" / "good" / "README").write_text("touched\n")
    (d / "task.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "py-add",
                "stack": "python",
                "start_role": "dev",
                "subject": "T-001-01",
                "spec": "add()",
                "budget_usd": budget,
            }
        )
    )
    expect: dict[str, Any] = {"must_pass": ["python3 -m unittest -q test_m"]}
    if must_not_change:
        expect["must_not_change"] = must_not_change
    (d / "expect.yaml").write_text(yaml.safe_dump(expect))
    return load_task(d)


def test_fake_good_passes_and_records_metrics(tmp_path: Path, store: Store) -> None:
    h = harness(tmp_path, store)
    run_id, [r] = h.run_suite("tmp", [py_task(tmp_path)], "base", fake="good")
    assert r.passed and r.outcome == "done" and r.failures == []
    assert r.rounds == 3  # dev, gate_code, qa
    assert r.cost_usd == pytest.approx(3 * FAKE_USAGE.cost_usd)
    assert r.tokens == 3 * (FAKE_USAGE.input_tokens + FAKE_USAGE.output_tokens)
    assert (r.escalations, r.loop_kills, r.verify_fails) == (0, 0, 0)
    repo = EvalRepo(store.db)
    assert repo.results(run_id) == [r]
    run = repo.latest_run("base")
    assert run is not None and run.id == run_id and run.fake == "good" and run.suite == "tmp"
    assert len(run.config_hash) == 12 and run.git_sha


def test_fake_bad_fails_hidden_tests(tmp_path: Path, store: Store) -> None:
    _, [r] = harness(tmp_path, store).run_suite("tmp", [py_task(tmp_path)], "base", fake="bad")
    assert r.outcome == "done" and not r.passed
    assert len(r.failures) == 1 and r.failures[0].startswith("must_pass failed")


def test_must_not_change_fails_even_when_tests_pass(tmp_path: Path, store: Store) -> None:
    task = py_task(tmp_path, must_not_change=["README"])
    _, [r] = harness(tmp_path, store).run_suite("tmp", [task], "base", fake="good")
    assert not r.passed and r.failures == ["changed forbidden file README"]


def test_budget_stops_the_drive(tmp_path: Path, store: Store) -> None:
    # two fake runs cost 0.02 ≥ budget → stop before qa
    _, [r] = harness(tmp_path, store).run_suite("tmp", [py_task(tmp_path, budget=0.02)], "b", fake="good")
    assert r.outcome == "budget" and r.rounds == 2 and not r.passed
    assert r.failures[0] == "factory outcome budget"


def test_escalation_is_human_outcome(tmp_path: Path, store: Store) -> None:
    task = py_task(tmp_path)
    good = fake_runner(task, "good")

    def handler(req: AgentRequest) -> FakeTurn | str:
        if req.role == "gate_code":
            return FakeTurn(
                text="```handoff\n"
                + yaml.safe_dump(
                    {
                        "subject": req.subject,
                        "from": "gate_code",
                        "to": "human",
                        "status": "needs_human",
                        "did": ["stuck"],
                    }
                )
                + "```\n"
            )
        assert good.handler is not None
        return good.handler(req)

    def build(cfg: Any, **kw: Any) -> Services:
        return build_services(cfg, **{**kw, "runner": FakeRunner(handler=handler)})

    _, [r] = harness(tmp_path, store, build=build).run_suite("tmp", [task], "b", fake="good")
    assert r.outcome == "human" and r.escalations == 1 and r.rounds == 2 and not r.passed


def test_max_steps(tmp_path: Path, store: Store) -> None:
    _, [r] = harness(tmp_path, store, max_steps=1).run_suite("tmp", [py_task(tmp_path)], "b", fake="good")
    assert r.outcome == "max_steps" and r.rounds == 1


def test_harness_error_is_recorded_not_raised(tmp_path: Path, store: Store) -> None:
    task = py_task(tmp_path)
    shutil.rmtree(task.fake_dir("bad"))
    run_id, [r] = harness(tmp_path, store).run_suite("tmp", [task], "b", fake="bad")
    assert r.outcome == "error" and "no scripted solution" in r.failures[0]
    assert EvalRepo(store.db).results(run_id) == [r]


@needs_go
@pytest.mark.parametrize("task_id", [t.id for t in load_suite(SMOKE)])
def test_smoke_wrong_solution_fails_hidden_tests(tmp_path: Path, store: Store, task_id: str) -> None:
    _, [r] = harness(tmp_path, store).run_suite("smoke", [load_task(SMOKE / task_id)], "bad", fake="bad")
    assert r.outcome == "done" and not r.passed
    assert any(f.startswith("must_pass failed") for f in r.failures)


@needs_go
def test_cli_evals_run_smoke_fake_end_to_end(tmp_path: Path) -> None:
    path = tmp_path / "factory.yaml"
    path.write_text(yaml.safe_dump({"state_dir": "./state", "plugins": ["factory.evals"]}))
    cli_mod._mount_plugins(["--config", str(path)])
    runner = CliRunner()
    r = runner.invoke(
        cli_mod.app,
        ["--config", str(path), "evals", "run", "--suite", "smoke", "--variant", "base", "--fake"],
    )
    assert r.exit_code == 0, r.output
    assert r.output.count("PASS ") == 4 and "FAIL" not in r.output
    assert '"passed": 4, "tasks": 4' in r.output

    r2 = runner.invoke(
        cli_mod.app,
        [
            "--config",
            str(path),
            "evals",
            "run",
            "--suite",
            "smoke",
            "--variant",
            "cand",
            "--fake",
            "--solution",
            "bad",
            "--task",
            "go-chunk",
        ],
    )
    assert r2.exit_code == 0 and "FAIL go-chunk" in r2.output
    cmp = runner.invoke(cli_mod.app, ["--config", str(path), "evals", "compare", "base", "cand"])
    assert cmp.exit_code == 1  # regression → non-zero
    assert "go-chunk: pass→fail" in cmp.output and "go-median-fix: missing in B" in cmp.output
    listing = runner.invoke(cli_mod.app, ["--config", str(path), "evals", "list"])
    assert listing.exit_code == 0 and "base" in listing.output and "pass=4/4" in listing.output
