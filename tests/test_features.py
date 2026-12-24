"""Reads for the web UI: features of a project, the timeline, the state, pause (FEAT-002.AC17, AC18, AC20)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from factory import events as ev
from factory.human import HumanError, HumanService, NotFound
from factory.ids import new_id
from factory.models import AgentResult, DaySpend, Event, Job, OutageInfo, RunPlan, Usage
from factory.queue.sqlite import SqliteQueue
from factory.store.human import READY_CAUSE
from tests.fakes import make_config, make_services


@pytest.fixture
def svc(tmp_path: Path) -> Iterator[HumanService]:
    cfg = make_config(tmp_path, queue={"kind": "sqlite", "worktrees": False}, plugins=["factory.queue"])
    s = make_services(tmp_path, cfg)
    yield HumanService(cfg, s)
    s.store.close()


def queue(svc: HumanService) -> SqliteQueue:
    assert isinstance(svc.s.queue, SqliteQueue)
    return svc.s.queue


def emit(svc: HumanService, kind: str, subject: str, *, run_id: str | None = None, **data: Any) -> Event:
    now = svc.s.clock.now()
    e = Event(
        id=new_id("E", now),
        ts=now,
        kind=kind,
        project="demo",
        subject=subject,
        role="dev",
        run_id=run_id,
        job_id=new_id("J", now),
        data=data,
    )
    svc.s.events.emit(e)
    return e


def ask(svc: HumanService, subject: str, cause: str = "needs_human") -> str:
    e = emit(svc, ev.ESCALATED, subject, cause=cause)
    svc.repo.open_from_event(e)
    return "Q" + e.id.removeprefix("E")


def close(svc: HumanService, rid: str, state: str = "dismissed") -> None:
    assert svc.repo.close(rid, state, answer="", by="t", now=svc.s.clock.now())


def job(svc: HumanService, subject: str, role: str = "dev") -> Job:
    emit(svc, ev.JOB_ENQUEUED, subject)  # as every real enqueue does: it makes the feature seen
    return svc.s.queue.enqueue(Job(id="", project="demo", subject=subject, role=role))


def lease(svc: HumanService) -> Job:
    got = svc.s.queue.lease("w", ["stage"], 600)
    assert got
    return got


def run(
    svc: HumanService, rid: str, subject: str, cost: float | None = None, model: str | None = None
) -> None:
    project = svc.cfg.project("demo")
    plan = RunPlan(
        run_id=rid,
        project=project,
        role="dev",
        subject=subject,
        worktree=project.repo_path,
        model="sonnet",
        max_turns=1,
        timeout_s=1,
    )
    svc.s.store.runs.start(plan, job_id=None, started_at=svc.s.clock.now())
    if cost is not None:
        result = AgentResult(status="ok", usage=Usage(cost_usd=cost), model=model)
        svc.s.store.runs.finish(rid, result, finished_at=svc.s.clock.now())


def only(svc: HumanService) -> dict[str, Any]:
    (f,) = svc.features("demo")
    return f


# -- which features


def test_features_listed_once_highest_number_first(svc: HumanService) -> None:
    fid, _ = svc.submit("demo", "build it")
    run(svc, "R1", "T-999-01")  # only a task, run by hand
    emit(svc, ev.ESCALATED, "FEAT-1000")
    emit(svc, ev.ESCALATED, "T-1000-02")
    emit(svc, ev.ESCALATED, "notes")
    got = svc.features("demo")
    assert [f["feature"] for f in got] == ["FEAT-1000", "FEAT-999", fid]
    assert [f["request"] for f in got] == [None, None, "build it"]


def test_unknown_project_or_feature(svc: HumanService) -> None:
    with pytest.raises(NotFound):
        svc.features("x")
    with pytest.raises(NotFound):
        svc.feature("x", "FEAT-001")
    with pytest.raises(NotFound, match="no feature"):
        svc.feature("demo", "FEAT-001")


# -- state


def test_stopped_and_dead_job(svc: HumanService) -> None:
    run(svc, "R1", "FEAT-001")  # a run left `running` by a killed worker decides nothing
    assert (only(svc)["state"], only(svc)["stages"]) == ("stopped", [])
    j = job(svc, "FEAT-001")
    queue(svc).cancel(j.id)
    assert only(svc)["state"] == "stopped"


def test_queued_running_waiting(svc: HumanService) -> None:
    job(svc, "T-001-01")
    job(svc, "T-001-02", "qa")
    queued = only(svc)
    assert queued["state"] == "queued"
    # jobs enqueued within one millisecond have no defined order
    assert sorted((s["subject"], s["role"], s["request"]) for s in queued["stages"]) == [
        ("T-001-01", "dev", None),
        ("T-001-02", "qa", None),
    ]
    leased = lease(svc)  # running beats queued
    running = only(svc)
    assert running["state"] == "running"
    assert [s["subject"] for s in running["stages"]] == [leased.subject]
    first, second = ask(svc, "T-001-02"), ask(svc, "FEAT-001", "rounds")  # waiting beats running
    waiting = only(svc)
    assert waiting["state"] == "waiting"
    assert [(s["request"], s["cause"]) for s in waiting["stages"]] == [
        (first, "needs_human"),
        (second, "rounds"),
    ]


def test_waiting_beats_queued_and_finished(svc: HumanService) -> None:
    close(svc, ask(svc, "FEAT-001", READY_CAUSE))
    assert only(svc)["state"] == "finished"
    task = ask(svc, "T-001-01")  # a task request on a finished feature
    assert only(svc)["state"] == "waiting"
    close(svc, task)
    assert only(svc)["state"] == "stopped"  # the newest request is no longer the feature_ready one
    job(svc, "FEAT-001")
    ask(svc, "FEAT-001")
    assert only(svc)["state"] == "waiting"


@pytest.mark.parametrize("running", [False, True])
def test_jobs_beat_finished(svc: HumanService, running: bool) -> None:
    close(svc, ask(svc, "FEAT-001", READY_CAUSE))
    job(svc, "FEAT-001")
    if running:
        lease(svc)
    assert only(svc)["state"] == ("running" if running else "queued")


def test_answered_ready_request_is_not_finished(svc: HumanService) -> None:
    close(svc, ask(svc, "FEAT-001", READY_CAUSE), "answered")
    assert only(svc)["state"] == "stopped"


def test_live_jobs_have_no_limit(svc: HumanService) -> None:
    with svc.s.store.db.tx():
        for _ in range(1001):
            job(svc, "FEAT-001")
    assert len(only(svc)["stages"]) == 1001
    assert svc.state()["jobs"] == {"queued": 1001, "running": 0}


# -- timeline


def test_timeline(svc: HumanService) -> None:
    run(svc, "R1", "FEAT-001", cost=0.100004, model="claude-x")
    run(svc, "R2", "T-001-01", cost=0.2)
    run(svc, "R3", "T-001-01")
    run(svc, "R4", "FEAT-002", cost=5.0)
    emit(svc, ev.HANDOFF_ACCEPTED, "T-001-01", run_id="R2", status="system")
    emit(svc, ev.HANDOFF_ACCEPTED, "T-001-01", run_id="R2", status="ready_for_review")
    closed = ask(svc, "FEAT-001", "denied")
    close(svc, closed, "answered")
    open_ = ask(svc, "T-001-01")

    f = svc.feature("demo", "FEAT-001")
    runs = f["runs"]
    assert [(r["subject"], r["model"], r["status"], r["handoff_status"]) for r in runs] == [
        ("FEAT-001", "claude-x", "ok", None),
        ("T-001-01", "sonnet", "ok", "ready_for_review"),
        ("T-001-01", "sonnet", "running", None),
    ]
    assert runs[0]["end"] and runs[2]["start"]
    assert (runs[2]["end"], runs[2]["cost_usd"]) == (None, None)
    total = sum(r["cost_usd"] or 0 for r in runs)
    assert f["cost_usd"] == round(total, 4) == svc.details(open_)["cost_usd"] == 0.3
    assert [(r["id"], r["state"], r["cause"]) for r in f["requests"]] == [
        (closed, "answered", "denied"),
        (open_, "open", "needs_human"),
    ]


# -- factory state, pause


def test_state_pause_and_outage(svc: HumanService) -> None:
    job(svc, "FEAT-001", "ba")
    leased = lease(svc)
    job(svc, "FEAT-002", "ba")
    got = svc.state()
    assert got["paused"] is False and got["outage"] is None
    assert got["jobs"] == {"queued": 1, "running": 1}
    assert got["running"] == [{"project": "demo", "subject": "FEAT-001", "role": "ba", "job": leased.id}]
    assert got["today"] == {"day": None, "spent_usd": None, "limit_usd": None}  # no cost block

    until = svc.s.clock.now() + timedelta(hours=1)
    queue(svc).postpone(leased.id, OutageInfo(kind="api", reason="down", until=until), owner="w")
    assert svc.state()["outage"]["kind"] == "api"
    svc.pause()
    svc.pause()
    assert svc.state()["paused"] is True
    svc.resume()
    svc.resume()
    got = svc.state()
    assert got["paused"] is False and got["outage"] is None


def test_memory_queue(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    s = make_services(tmp_path, cfg)
    svc = HumanService(cfg, s)
    assert svc.state()["paused"] is False
    with pytest.raises(HumanError, match="sqlite"):
        svc.pause()
    s.store.close()


def test_snapshot_refuses_writes(svc: HumanService) -> None:
    db = svc.s.store.db
    with db.snapshot():
        with db.snapshot():
            pass
        with pytest.raises(RuntimeError, match="snapshot"), db.tx():
            pass
    with db.tx(), db.snapshot():
        pass
    svc.submit("demo", "still writes")


def test_snapshot_does_not_see_other_writers(svc: HumanService) -> None:
    other = make_services(svc.cfg.state_dir.parent, svc.cfg)
    try:
        with svc.s.store.db.snapshot():
            assert svc.repo.seen_features("demo") == []
            HumanService(svc.cfg, other).submit("demo", "meanwhile")
            assert svc.repo.seen_features("demo") == []
        assert svc.repo.seen_features("demo") == ["FEAT-001"]
    finally:
        other.store.close()


def test_state_reports_today(svc: HumanService) -> None:
    svc.s.hooks.set_day_spend(lambda: DaySpend(day="2026-01-01", spent_usd=1.0, limit_usd=None))
    assert svc.state()["today"] == {"day": "2026-01-01", "spent_usd": 1.0, "limit_usd": None}
