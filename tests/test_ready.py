"""pm `done` (FEAT-001 AC5-AC12): the pipeline stops and one ready request waits for the human."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import events as ev
from factory.cli import app
from factory.contexts.ctxkit import CtxkitContext
from factory.human import HumanError, HumanService
from factory.models import Event, Handoff, HumanRequest, Job, ProjectRef, StageResult
from factory.orchestrator import Orchestrator
from factory.progress import visits_without_progress
from factory.runners.fake import FakeRunner
from factory.services import Services
from factory.store import Store
from factory.store.trace import TraceRepo
from factory.trace.metrics import report
from factory.worker import run_next
from tests.fakes import FakeClock, make_config, make_services
from tests.helpers import ho, stage_job

F = "FEAT-001"
DONE = ho(F, "pm", "human", "done")


@pytest.fixture
def svc(orch: Orchestrator) -> HumanService:
    project = orch.cfg.project("demo")
    qa = ho(F, "qa", "pm", "done")
    assert isinstance(orch.s.runner, FakeRunner)
    orch.s.runner.add("qa", qa, subject=F)
    orch.run_stage(stage_job(F, "qa"))
    assert orch.s.context.latest_handoff(project, project.repo_path, F) is not None
    return HumanService(orch.cfg, orch.s)


def _runner(orch: Orchestrator) -> FakeRunner:
    assert isinstance(orch.s.runner, FakeRunner)
    return orch.s.runner


def _job(n: int = 1, **payload: Any) -> Job:
    return stage_job(F, "pm", **payload).model_copy(update={"id": f"J-pm-{n}"})


def _finish(orch: Orchestrator, job: Job) -> StageResult:
    _runner(orch).add("pm", DONE, subject=F)
    return orch.run_stage(job)


def _events(s: Services, kind: str) -> list[Event]:
    return s.store.events.list(kind=kind)


def _requests(s: Services) -> list[HumanRequest]:
    return s.store.human.requests(state=None)


def _dead(orch: Orchestrator, job: Job) -> None:
    orch.emit(ev.JOB_DEAD, project="demo", subject=F, role="pm", job_id=job.id, error="boom")


def test_done_stops_and_opens_one_ready_request(orch: Orchestrator, svc: HumanService) -> None:
    before = len(_events(orch.s, ev.JOB_ENQUEUED))
    result = _finish(orch, _job())
    assert (result.status, result.next_role, result.enqueued) == ("done", "human", [])
    assert len(_events(orch.s, ev.JOB_ENQUEUED)) == before
    (r,) = svc.inbox()
    assert (r.cause, r.role, r.subject, r.run_id) == ("feature_ready", "pm", F, result.run_id)
    assert r.reason == f"{F} is ready for your review and merge (branch ctx/{F})"
    assert svc.details(r.id)["request"]["cause"] == "feature_ready"
    (ready,) = _events(orch.s, ev.FEATURE_READY)
    assert ready.data["handoff_id"] == result.handoff_id
    assert not _events(orch.s, ev.FEATURE_DONE)


def test_finish_is_not_an_escalation(orch: Orchestrator, svc: HumanService) -> None:
    def state() -> tuple[Any, ...]:
        m = report(TraceRepo(orch.s.store.db))["metrics"]
        return m["escalation_rate"], m["escalations_by_cause"]

    before = state()
    _finish(orch, _job())
    assert state()[1] == before[1] and state()[0] == before[0]
    assert not _events(orch.s, ev.ESCALATED)
    kinds = [ev.ROUTE_DECIDED, ev.HANDOFF_ACCEPTED, ev.ESCALATED]
    tree = orch.s.store.events.subject_tree("demo", F, kinds)
    assert visits_without_progress(tree, F, "pm") == 1


def test_crash_while_finishing_leaves_nothing(
    orch: Orchestrator, svc: HumanService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(e: Event) -> None:
        raise RuntimeError("crash")

    project = orch.cfg.project("demo")
    with monkeypatch.context() as m:
        m.setattr(orch.s.store.human, "open_from_event", boom)
        with pytest.raises(RuntimeError):
            _finish(orch, _job())
    last = orch.s.context.latest_handoff(project, project.repo_path, F)
    assert last is not None and last.from_role == "qa"
    assert not _events(orch.s, ev.FEATURE_READY) and not _requests(orch.s)
    assert not [e for e in _events(orch.s, ev.HANDOFF_ACCEPTED) if e.role == "pm"]
    assert _finish(orch, _job()).status == "done"
    assert len(_requests(orch.s)) == 1


def _close(svc: HumanService, how: str) -> None:
    (r,) = svc.inbox()
    if how == "dismissed":
        svc.dismiss(r.id, "merged")
    elif how == "answered":
        svc.answer(r.id, "add a flag")


@pytest.mark.parametrize("how", ["open", "dismissed", "answered"])
@pytest.mark.parametrize("cap_reached", [False, True])
def test_rerun_and_dead_finishing_job_change_nothing(
    orch: Orchestrator, svc: HumanService, how: str, cap_reached: bool
) -> None:
    first = _finish(orch, _job())
    _close(svc, how)
    if cap_reached:
        orch.cfg = orch.cfg.model_copy(update={"max_visits_without_progress": 1})
    rows, calls = _requests(orch.s), len(_runner(orch).calls)
    events = len(orch.s.store.events.list())
    again = orch.run_stage(_job())
    assert (again.status, again.run_id, again.handoff_id) == ("done", first.run_id, first.handoff_id)
    assert again.enqueued == [] and len(_runner(orch).calls) == calls
    assert len(orch.s.store.events.list()) == events
    _dead(orch, _job())
    assert _requests(orch.s) == rows


@pytest.mark.parametrize("how", ["open", "dismissed"])
def test_second_done_opens_no_second_request(orch: Orchestrator, svc: HumanService, how: str) -> None:
    _finish(orch, _job(1))
    _close(svc, how)
    rows = _requests(orch.s)
    assert _finish(orch, _job(2)).status == "done"
    assert _requests(orch.s) == rows
    assert len(_events(orch.s, ev.FEATURE_READY)) == 2


def test_dismiss_closes_without_a_job(orch: Orchestrator, svc: HumanService) -> None:
    _finish(orch, _job())
    before = len(_events(orch.s, ev.JOB_ENQUEUED))
    _close(svc, "dismissed")
    assert [r.state for r in _requests(orch.s)] == ["dismissed"] and not svc.inbox()
    assert len(_events(orch.s, ev.JOB_ENQUEUED)) == before


def test_answer_resumes_pm_and_allows_a_new_request(orch: Orchestrator, svc: HumanService) -> None:
    _finish(orch, _job(1))
    _finish(orch, _job(2))
    (r,) = svc.inbox()
    with pytest.raises(HumanError):
        svc.answer(r.id, "  ")
    assert svc.inbox() == [r]
    job = svc.answer(r.id, "add a --dry-run flag")
    assert (job.role, job.subject) == ("pm", F)
    assert [x.state for x in _requests(orch.s)] == ["answered"]
    calls = len(_runner(orch).calls)
    assert _finish(orch, job).status == "done"  # a resumed job is not taken for a crashed one
    assert len(_runner(orch).calls) == calls + 1
    assert "add a --dry-run flag" in _runner(orch).calls[-1].prompt
    assert [x.state for x in _requests(orch.s)] == ["answered", "open"]


def test_repeated_finding_wins_over_done(orch: Orchestrator, svc: HumanService) -> None:
    project = orch.cfg.project("demo")
    finding = {"id": "F1", "sev": "blocker", "msg": "broken", "ref": "AC1"}
    for _ in range(3):
        text = ho(F, "gate_code", "dev", "changes_requested", findings=[finding])
        _runner(orch).add("gate_code", text, subject=F)
        orch.run_stage(stage_job(F, "gate_code"))
    _runner(orch).add("qa", ho(F, "qa", "pm", "done"), subject=F)
    orch.run_stage(stage_job(F, "qa").model_copy(update={"id": "J-qa-2"}))
    assert orch.s.context.findings(project, project.repo_path, F)[0].rounds >= 2
    seen = len(_events(orch.s, ev.ESCALATED))
    assert _finish(orch, _job()).status == "escalated"
    assert [e.data["cause"] for e in _events(orch.s, ev.ESCALATED)[seen:]] == ["rounds"]
    assert not _events(orch.s, ev.FEATURE_READY)


def test_ctxkit_never_finishes(tmp_path: Path) -> None:
    ctx = object.__new__(CtxkitContext)  # needs no instance state (ctxkit is optional)
    project = ProjectRef(name="demo", repo_path=tmp_path)
    handoff = Handoff(subject=F, from_role="pm", to_role="human", status="done")
    assert ctx.finishes(project, tmp_path, handoff) is False


def test_ready_request_through_worker_and_cli(tmp_path: Path) -> None:
    """AC5, AC6, AC8 end to end: the worker completes the job, the CLI shows and dismisses the request."""
    (tmp_path / "repo").mkdir()
    doc = {
        "state_dir": "./state",
        "plugins": ["factory.queue"],
        "queue": {"kind": "sqlite"},
        "projects": {"demo": {"repo_path": "./repo", "stack": "go"}},
    }
    conf = tmp_path / "factory.yaml"
    conf.write_text(yaml.safe_dump(doc))

    def cli(*args: str) -> str:
        res = CliRunner().invoke(app, ["--config", str(conf), *args])
        assert res.exit_code == 0, res.output
        return res.output

    cfg = make_config(tmp_path)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(tmp_path / "state/factory.db")
    runner = FakeRunner().add("qa", ho(F, "qa", "pm", "done"), subject=F).add("pm", DONE, subject=F)
    services = make_services(tmp_path, cfg, store=store, clock=FakeClock(), runner=runner)
    o = Orchestrator(cfg, services)
    o.run_stage(stage_job(F, "qa"))
    while run_next(o)[0]:
        pass
    (done,) = [e for e in _events(services, ev.JOB_DONE) if e.role == "pm"]
    assert done.data["status"] == "done"
    store.close()

    (item,) = json.loads(cli("inbox", "--json"))
    assert (item["cause"], item["role"], item["subject"]) == ("feature_ready", "pm", F)
    for out in (cli("inbox"), cli("show", item["id"])):
        assert "feature_ready" in out and f"ctx/{F}" in out
    cli("dismiss", item["id"], "merged")
    assert "nothing waits" in cli("inbox")
