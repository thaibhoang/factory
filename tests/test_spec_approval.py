"""A human approves the spec before pm plans the feature (C5)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from factory import events as ev
from factory.human import HumanError, HumanService
from factory.models import Job
from factory.orchestrator import Orchestrator
from factory.services import Services
from factory.worker import run_next
from tests.fakes import make_config, make_services
from tests.helpers import ho
from tests.test_human import QUEUE, F, Script, only

REVIEW = ho(F, "ba", "gate_spec", "needs_review")
APPROVED = ho(F, "gate_spec", "pm", "approved")
PLAN = ho(F, "pm", "tech", "ready_for_plan")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Any]:
    opened: list[Services] = []

    def make(*texts: str, approve: bool | None = None) -> tuple[HumanService, Orchestrator, Script]:
        repo = tmp_path / "repo"
        repo.mkdir(exist_ok=True)
        project: dict[str, Any] = {"repo_path": str(repo), "stack": "go"}
        if approve is not None:
            project["approve_spec"] = approve
        cfg = make_config(tmp_path, plugins=["factory.queue"], queue=QUEUE, projects={"demo": project})
        run = Script(*texts)
        s = make_services(tmp_path, cfg, runner=run)
        opened.append(s)
        return HumanService(cfg, s), Orchestrator(cfg, s), run

    yield make
    for s in opened:
        s.store.close()


def steps(orch: Orchestrator, n: int) -> Any:
    res = None
    for _ in range(n):
        _, res = run_next(orch)
    return res


def test_an_approved_spec_waits_for_the_human_by_default(env: Any) -> None:
    svc, orch, run = env(REVIEW, APPROVED, PLAN)
    svc.submit("demo", "x")
    res = steps(orch, 2)
    assert (res.status, res.next_role, res.enqueued) == ("waiting", "human", [])
    assert run_next(orch) == (False, None)
    r = only(svc)
    assert (r.cause, r.role) == ("approve_spec", "gate_spec")
    assert orch.s.store.events.list(kind=ev.ESCALATED) == []  # not an incident

    job = svc.approve(r.id, "keep it small")
    assert job.role == "pm" and svc.inbox() == []
    with pytest.raises(HumanError, match="already closed"):
        svc.approve(r.id)
    res = steps(orch, 1)
    assert res.next_role == "tech" and "keep it small" in run.reqs[-1].prompt


def test_changes_go_back_to_the_ba_and_need_a_new_approval(env: Any) -> None:
    svc, orch, run = env(REVIEW, APPROVED, REVIEW, APPROVED, PLAN)
    svc.submit("demo", "Owners log in")
    steps(orch, 2)
    r = only(svc)
    with pytest.raises(HumanError, match="write an answer"):
        svc.answer(r.id)
    assert svc.answer(r.id, "SMS only").role == "ba"
    assert not orch.s.store.human.spec_approved("demo", F)
    steps(orch, 2)
    assert "SMS only" in run.reqs[2].prompt and "Owners log in" in run.reqs[2].prompt
    svc.approve(only(svc).id)
    assert steps(orch, 1).next_role == "tech"


def test_many_rounds_of_changes_are_not_a_loop(env: Any) -> None:
    svc, orch, _ = env(*[REVIEW, APPROVED] * 7)
    svc.submit("demo", "x")
    for i in range(6):  # more than max_visits_without_progress
        assert steps(orch, 2).status == "waiting"
        svc.answer(only(svc).id, f"change {i}")
    assert steps(orch, 2).status == "waiting"
    assert orch.s.store.events.list(kind=ev.ESCALATED) == []


def test_cli_approve(env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from factory import cli

    svc, orch, _ = env(REVIEW, APPROVED)
    svc.submit("demo", "x")
    steps(orch, 2)
    monkeypatch.setattr(cli, "_human", lambda: svc)
    res = CliRunner().invoke(cli.app, ["approve", only(svc).id[-6:]])
    assert res.exit_code == 0 and "goes on at pm" in res.output
    assert CliRunner().invoke(cli.app, ["approve", "nope"]).exit_code != 0


def test_a_trivial_spec_waits_too(env: Any) -> None:
    svc, orch, _ = env(ho(F, "ba", "pm", "spec_ready"))
    svc.submit("demo", "x")
    assert steps(orch, 1).status == "waiting"
    assert svc.approve(only(svc).id).role == "pm"


def test_pm_cannot_go_around_the_approval(env: Any) -> None:
    """A spec with open questions goes to pm, who answers them and wants to plan: still no approval."""
    svc, orch, _ = env(ho(F, "ba", "gate_spec", "needs_review", open=["?"]), PLAN, PLAN)
    svc.submit("demo", "x")
    assert steps(orch, 1).next_role == "pm"
    assert steps(orch, 1).status == "waiting"
    r = only(svc)
    assert (r.cause, r.role) == ("approve_spec", "pm")
    svc.approve(r.id)
    assert steps(orch, 1).next_role == "tech"  # pm runs again, now approved


def test_an_escalation_still_wins(env: Any) -> None:
    svc, orch, _ = env(ho(F, "ba", "human", "needs_human", open=["?"]))
    svc.submit("demo", "x")
    assert steps(orch, 1).status == "escalated"
    r = only(svc)
    assert r.cause == "needs_human"
    with pytest.raises(HumanError, match="not a spec"):
        svc.approve(r.id)


def test_a_rerun_after_a_crash_asks_once(env: Any) -> None:
    svc, orch, run = env(REVIEW, APPROVED)
    svc.submit("demo", "x")
    steps(orch, 2)
    r = only(svc)
    job: Job = orch.s.queue.get(r.job_id)
    assert orch.run_stage(job).status == "waiting" and len(run.reqs) == 2  # no agent run
    orch.emit(ev.JOB_DEAD, project="demo", subject=F, role="gate_spec", job_id=job.id, error="lease expired")
    assert only(svc).model_dump() == r.model_dump()
    svc.approve(r.id)
    assert orch.run_stage(job).status == "waiting"
    orch.emit(ev.JOB_DEAD, project="demo", subject=F, role="gate_spec", job_id=job.id, error="lease expired")
    assert svc.inbox() == []


def test_it_can_be_turned_off_per_project(env: Any) -> None:
    svc, orch, _ = env(REVIEW, APPROVED, approve=False)
    svc.submit("demo", "x")
    assert steps(orch, 2).next_role == "pm" and svc.inbox() == []


def test_show_names_the_files_to_review(env: Any, tmp_path: Path) -> None:
    svc, orch, _ = env(REVIEW, APPROVED)
    wt = tmp_path / "wt"
    wt.mkdir()
    orch.s.git.changed[str(wt)] = ["docs/specs/FEAT-001.md"]
    svc._enqueue("demo", F, "gate_spec", {"worktree": str(wt)}, "k")
    orch.s.runner.texts.pop(0)
    steps(orch, 1)
    assert svc.details(only(svc).id)["to_review"] == [str(wt / "docs/specs/FEAT-001.md")]


def test_a_feature_from_request_to_ready(env: Any) -> None:
    """C5 and C6 together: submit, change the spec, approve, build, one question, finish. Two stops by design
    plus one question; nothing else ever waits, and nothing is reported as an incident except the question."""
    ask = ho(F, "pm", "human", "needs_human", open=["SMS or app?"])
    texts = [REVIEW, APPROVED, REVIEW, APPROVED, ask, ho(F, "pm", "dev", "ready_for_dev")]
    texts += [ho(F, "dev", "gate_code", "ready_for_review"), ho(F, "gate_code", "qa", "approved")]
    texts += [ho(F, "qa", "pm", "done"), ho(F, "pm", "human", "done")]
    svc, orch, run = env(*texts)
    svc.submit("demo", "Owners log in")
    steps(orch, 2)
    svc.answer(only(svc).id, "mention lockout")
    steps(orch, 2)
    svc.approve(only(svc).id)
    steps(orch, 1)
    assert only(svc).cause == "needs_human"
    svc.answer(only(svc).id, "app")
    res = steps(orch, 5)
    assert (res.status, only(svc).cause) == ("done", "feature_ready")
    assert run_next(orch) == (False, None)
    assert [e.data["cause"] for e in orch.s.store.events.list(kind=ev.ESCALATED)] == ["needs_human"]
    assert "mention lockout" in run.reqs[-1].prompt
    svc.dismiss(only(svc).id, "merged")
    assert svc.inbox() == []
