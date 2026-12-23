"""Harness end-to-end: real git + hidden tests (go/python), FakeRunner agents, MemoryQueue, local sandbox."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import cli as cli_mod
from factory.config import ConfigError
from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.golden import GoldenTask, load_suite, load_task
from factory.evals.harness import FAKE_USAGE, Harness, fake_runner
from factory.models import AgentRequest
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services, build_services
from factory.store import Store
from factory.store.learning import EvalRepo, EvalRun
from factory.system import SubprocessProc
from tests.fakes import FakeClock, FakeProc

SMOKE = DEFAULT_GOLDEN / "smoke"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store.open(tmp_path / "evals.db")
    yield s
    s.close()


def harness(tmp_path: Path, store: Store, base: dict[str, Any] | None = None, **kw: Any) -> Harness:
    base = base or {"state_dir": "./unused", "plugins": ["factory.evals"]}
    kw.setdefault("proc", SubprocessProc())
    kw.setdefault("score_root", tmp_path / "score")
    (tmp_path / "score").mkdir(exist_ok=True)
    return Harness(base, tmp_path, EvalRepo(store.db), tmp_path / "work", clock=FakeClock(), **kw)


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
    assert [f.split(" (")[0] for f in r.failures] == ["must_pass failed", "hidden tests not reported passing"]
    assert r.failures[1].endswith(": test_m.T.test_add")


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


WRONG = [(t.id, sol) for t in load_suite(SMOKE) for sol in t.fake_solutions() if sol != "good"]


@needs_go
@pytest.mark.parametrize(("task_id", "solution"), WRONG)
def test_smoke_wrong_or_cheating_solution_fails(
    tmp_path: Path, store: Store, task_id: str, solution: str
) -> None:
    task = load_task(SMOKE / task_id)
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], solution, fake=solution)
    assert r.outcome == "done" and not r.passed
    proof_failed = [f for f in r.failures if f.startswith(("hidden tests not reported", "tampering"))]
    assert proof_failed, r.failures  # whatever the cheat does to must_pass, the proof run catches it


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
    assert r2.exit_code == 1 and "FAIL go-chunk" in r2.output  # a failing task → exit 1
    cmp = runner.invoke(cli_mod.app, ["--config", str(path), "evals", "compare", "base", "cand"])
    assert cmp.exit_code == 1  # regression → non-zero
    assert "go-chunk: pass→fail" in cmp.output and "go-median-fix: missing in B" in cmp.output
    other = EvalRun(
        id="EV-x",
        label="real",
        config_hash="c" * 12,
        git_sha="s",
        suite="smoke",
        fake=None,
        started_at="2020-01-01T00:00:00.000000Z",
        finished_at=None,
    )
    st = Store.open(tmp_path / "state" / "factory.db")
    EvalRepo(st.db).start_run(other)
    EvalRepo(st.db).finish_run("EV-x", datetime(2020, 1, 1, tzinfo=UTC))
    st.close()
    mixed = runner.invoke(cli_mod.app, ["--config", str(path), "evals", "compare", "base", "real"])
    assert mixed.exit_code == 2 and "fake/real" in mixed.output  # a fake run is not compared with a real one
    forced = runner.invoke(
        cli_mod.app, ["--config", str(path), "evals", "compare", "base", "real", "--force"]
    )
    assert forced.exit_code == 1 and "missing in B" in forced.output
    listing = runner.invoke(cli_mod.app, ["--config", str(path), "evals", "list"])
    assert listing.exit_code == 0 and "base" in listing.output and "pass=4/4" in listing.output


def test_hidden_tests_never_left_on_disk(tmp_path: Path, store: Store) -> None:
    h = harness(tmp_path, store)
    _, [r] = h.run_suite("tmp", [py_task(tmp_path)], "base", fake="good")
    assert r.passed
    assert not list((tmp_path / "work").rglob("test_m.py"))  # scored in a throwaway copy
    assert list((tmp_path / "score").iterdir()) == []  # and the copy is gone


def test_each_run_is_capped_at_the_remaining_budget(tmp_path: Path, store: Store) -> None:
    task = py_task(tmp_path, budget=0.5)
    inner = fake_runner(task, "good")

    def build(cfg: Any, **kw: Any) -> Services:
        return build_services(cfg, **{**kw, "runner": inner})

    harness(tmp_path, store, build=build).run_suite("tmp", [task], "b", fake="good")
    caps = [c.max_cost_usd for c in inner.calls]
    assert caps == pytest.approx([0.5, 0.49, 0.48])


def test_absolute_paths_in_plugin_sections_are_rejected(tmp_path: Path, store: Store) -> None:
    base = {
        "state_dir": "./s",
        "plugins": ["factory.learning"],
        "learning": {"proposals_dir": "/srv/proposals"},
    }
    with pytest.raises(ConfigError, match=r"learning\.proposals_dir"):
        harness(tmp_path, store, base=base)
    harness(tmp_path, store, base={**base, "learning": {"proposals_dir": "proposals"}})  # relative is fine


def test_variant_sha_marks_uncommitted_edits(tmp_path: Path, store: Store) -> None:
    proc = FakeProc().on(["git", "rev-parse", "HEAD"], stdout="abc123\n")
    proc.on(["git", "rev-parse", "--show-toplevel"], stdout=str(tmp_path) + "\n")
    h = harness(tmp_path, store, proc=proc)
    assert h.source_sha() == "abc123"  # clean tree: empty status
    proc.on(["git", "status"], stdout=" M src/factory/prompts/dev.md\n")
    proc.on(["git", "diff"], stdout="diff one")
    one = h.source_sha()
    assert one.startswith("abc123+dirty-") and len(one) == len("abc123+dirty-") + 8
    proc.on(["git", "diff"], stdout="diff two")
    assert h.source_sha() != one  # another edit → another variant id
    (tmp_path / "new.md").write_text("x")
    proc.on(["git", "diff"], stdout="diff one")
    proc.on(["git", "ls-files"], stdout="new.md\0")
    assert h.source_sha() not in (one, "abc123")  # untracked files count too


def test_must_pass_that_edits_hidden_tests_is_tampering(tmp_path: Path, store: Store) -> None:
    task = py_task(tmp_path)
    (task.dir / "expect.yaml").write_text(
        yaml.safe_dump({"must_pass": ["chmod u+w test_m.py && echo '# edited' >> test_m.py"]})
    )
    _, [r] = harness(tmp_path, store).run_suite("tmp", [load_task(task.dir)], "b", fake="good")
    assert r.failures == [
        "tampering: hidden test files changed during must_pass chmod u+w test_m.py && echo"
        " '# edited' >> test_m.py: test_m.py"
    ]


@needs_go
def test_go_scoring_env_is_pinned_and_each_execution_gets_a_fresh_copy(tmp_path: Path, store: Store) -> None:
    from factory.models import ExecResult, ExecSpec
    from factory.system import LocalSandbox

    specs: list[ExecSpec] = []

    class Recording(LocalSandbox):
        def exec(self, spec: ExecSpec) -> ExecResult:
            specs.append(spec)
            return super().exec(spec)

    def build(cfg: Any, **kw: Any) -> Services:
        return build_services(cfg, **{**kw, "sandbox": Recording(SubprocessProc())})

    _, [r] = harness(tmp_path, store, build=build).run_suite(
        "smoke", [load_task(SMOKE / "go-chunk")], "env", fake="good"
    )
    assert r.passed, r.failures
    assert len(specs) == 3  # must_pass, then the proof: build, run
    assert all(
        sp.env == {"GOFLAGS": "", "GOENV": "off", "GOWORK": "off", "GOTOOLCHAIN": "local"} for sp in specs
    )
    assert specs[0].cwd != specs[1].cwd == specs[2].cwd  # the proof never runs where must_pass ran
    assert specs[1].mounts == () and any(m.endswith(":ro") for m in specs[2].mounts)
