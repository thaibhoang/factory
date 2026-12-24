from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from factory import events as ev
from factory.config import FactoryConfig
from factory.models import Job, StageResult
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import DurableWorker
from factory.services import Services
from factory.system import SystemClock
from tests.fakes import make_services
from tests.queue.conftest import StubOrch, ok_result, qjob


def _q(s: Services) -> SqliteQueue:
    assert isinstance(s.queue, SqliteQueue)
    return s.queue


def _state(q: SqliteQueue, job_id: str) -> str:
    job = q.get(job_id)
    assert job is not None
    return job.state


def test_plugin_wires_durable_queue_and_worker(qservices: tuple[FactoryConfig, Services]) -> None:
    _, s = qservices
    assert isinstance(s.queue, SqliteQueue) and isinstance(s.worker, DurableWorker)


def test_runs_jobs_and_emits(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    for i in range(3):
        _q(s).enqueue(qjob(id=f"J{i}", subject=f"FEAT-00{i}"))
    orch = StubOrch(s, cfg, ok_result)
    assert s.worker.work(orch, once=True) == 1
    assert s.worker.work(orch, max_jobs=2) == 2
    assert [j.state for j in _q(s).jobs()] == ["done"] * 3
    assert orch.kinds().count(ev.JOB_DONE) == 3 and orch.kinds().count(ev.JOB_LEASED) == 3


def test_threads_run_each_job_once(tmp_path: Path) -> None:
    from tests.fakes import make_config

    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "workers": 3, "worktrees": False, "poll_s": 0.01, "max_concurrent": 3},
        worker={"kind": "durable"},
    )
    s = make_services(tmp_path, cfg)

    def slow(job: Job) -> StageResult:
        time.sleep(0.05)
        return ok_result(job)

    for i in range(6):
        _q(s).enqueue(qjob(id=f"J{i}", subject=f"FEAT-00{i}"))
    orch = StubOrch(s, cfg, slow)
    assert s.worker.work(orch, max_jobs=6) == 6
    assert sorted(j.id for j in orch.ran) == [f"J{i}" for i in range(6)]
    assert all(j.state == "done" and j.attempts == 1 for j in _q(s).jobs())


def _on_idle_poll(q: SqliteQueue, monkeypatch: pytest.MonkeyPatch, nth: int, act: Callable[[], None]) -> None:
    """Runs `act` on the nth lease that finds the queue paused (the worker is then waiting in `work()`)."""
    lease = q.lease
    polls = []

    def spy(owner: str, kinds: list[str], lease_s: float) -> Job | None:
        job = lease(owner, kinds, lease_s)
        if job is None and q.paused():
            polls.append(1)
            if len(polls) == nth:
                act()
        return job

    monkeypatch.setattr(q, "lease", spy)


@contextmanager
def _watchdog(worker: DurableWorker) -> Iterator[None]:
    """A worker that waits forever fails the test instead of hanging it."""
    timer = threading.Timer(10, worker.stop.set)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def test_paused_worker_waits_and_resume_starts_the_next_job(
    qservices: tuple[FactoryConfig, Services],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg, s = qservices
    q = _q(s)
    assert isinstance(s.worker, DurableWorker)
    q.enqueue(qjob(id="J1", subject="FEAT-001"))
    q.enqueue(qjob(id="J2", subject="FEAT-002"))

    def pause_first(job: Job) -> StageResult:
        if job.id == "J1":
            q.pause()  # `factory queue pause` from another process while the job runs
        return ok_result(job)

    states = []

    def resume() -> None:
        states.extend([_state(q, "J1"), _state(q, "J2")])
        q.resume()

    _on_idle_poll(q, monkeypatch, 5, resume)
    caplog.set_level(logging.INFO, logger="factory.queue.worker")
    with _watchdog(s.worker):
        assert s.worker.work(StubOrch(s, cfg, pause_first), max_jobs=2) == 2  # one call runs both
    assert states == ["done", "queued"]
    assert _state(q, "J2") == "done"
    messages = [r.getMessage() for r in caplog.records]
    assert sum("queue paused" in m for m in messages) == 1
    assert sum("queue resumed" in m for m in messages) == 1


def test_once_returns_while_paused(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    q = _q(s)
    assert isinstance(s.worker, DurableWorker)
    q.enqueue(qjob(id="J1"))
    q.pause()
    q.pause()
    with _watchdog(s.worker):
        assert s.worker.work(StubOrch(s, cfg, ok_result), once=True) == 0
        assert not s.worker.stop.is_set()  # it returned by itself
    assert _state(q, "J1") == "queued"


def test_sigterm_stops_paused_worker(
    qservices: tuple[FactoryConfig, Services], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, s = qservices
    q = _q(s)
    assert isinstance(s.worker, DurableWorker)
    q.enqueue(qjob(id="J1"))
    q.pause()
    signalled = []

    def term() -> None:  # calls the handler `work()` installed; delivery is covered by the test below
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        signalled.append(True)

    _on_idle_poll(q, monkeypatch, 3, term)
    with _watchdog(s.worker):
        assert s.worker.work(StubOrch(s, cfg, ok_result)) == 0
    assert signalled and _state(q, "J1") == "queued"


def test_crashing_stage_is_retried(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    _q(s).enqueue(qjob(id="J1"))

    def boom(job: Job) -> StageResult:
        raise RuntimeError("stage exploded")

    orch = StubOrch(s, cfg, boom)
    s.worker.work(orch, once=True)
    j = _q(s).get("J1")
    assert j and j.state == "queued" and j.not_before and "stage exploded" in (j.last_error or "")
    assert ev.JOB_FAILED in orch.kinds()


def test_heartbeat_renews_lease_while_running(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    q = _q(s)
    q.enqueue(qjob(id="J1"))
    seen = []

    def watch(job: Job) -> StageResult:
        seen.append(q.get("J1").lease_until)  # type: ignore[union-attr]
        time.sleep(0.25)  # heartbeat_s = 0.05
        seen.append(q.get("J1").lease_until)  # type: ignore[union-attr]
        return ok_result(job)

    s.worker.work(StubOrch(s, cfg, watch), once=True)
    assert seen[0] is not None and seen[1] is not None and seen[1] > seen[0]


def test_sigterm_finishes_current_job_and_stops(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    q = _q(s)
    q.enqueue(qjob(id="J1", subject="FEAT-001"))
    q.enqueue(qjob(id="J2", subject="FEAT-002"))

    def term(job: Job) -> StageResult:
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.1)
        return ok_result(job)

    before = signal.getsignal(signal.SIGTERM)
    assert s.worker.work(StubOrch(s, cfg, term)) == 1
    assert q.get("J1").state == "done" and q.get("J2").state == "queued"  # type: ignore[union-attr]
    assert signal.getsignal(signal.SIGTERM) is before


def test_killed_worker_job_is_released_after_lease_and_completes_once(tmp_path: Path) -> None:
    """Crash simulation: a worker process leases a job and is SIGKILLed mid-job."""
    from tests.fakes import make_config

    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "worktrees": False, "poll_s": 0.01},
        worker={"kind": "durable"},
    )
    s = make_services(tmp_path, cfg, clock=SystemClock())
    _q(s).enqueue(qjob(id="J1"))
    script = textwrap.dedent(
        f"""
        import pathlib, time
        from factory.queue.sqlite import SqliteQueue
        from factory.store import Store
        from factory.store.queue import QueueRepo
        from factory.system import SystemClock
        q = SqliteQueue(QueueRepo(Store.open(pathlib.Path({str(cfg.db_path)!r})).db), SystemClock())
        assert q.lease("doomed", ["stage"], 1.0) is not None
        print("leased", flush=True)
        time.sleep(60)  # "running the stage"
        """
    )
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    assert child.stdout is not None and child.stdout.readline().strip() == "leased"
    child.send_signal(signal.SIGKILL)
    child.wait(10)
    orch = StubOrch(s, cfg, ok_result)
    assert s.worker.work(orch, once=True) == 0  # lease still valid: nothing to run yet
    time.sleep(1.1)
    assert s.worker.work(orch, once=True) == 1
    j = _q(s).get("J1")
    assert j and j.state == "done" and j.attempts == 2 and [r.id for r in orch.ran] == ["J1"]
    assert s.worker.work(orch, once=True) == 0
    s.store.close()


def test_lost_lease_is_not_completed_or_merged(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    q = _q(s)
    q.enqueue(qjob(id="J1"))

    def stolen(job: Job) -> StageResult:
        q.cancel(job.id)  # e.g. reaped and re-leased elsewhere: our heartbeat is refused from now on
        time.sleep(0.2)  # heartbeat_s = 0.05
        return ok_result(job)

    orch = StubOrch(s, cfg, stolen)
    s.worker.work(orch, once=True)
    assert "job.lease_lost" in orch.kinds() and ev.JOB_DONE not in orch.kinds()
    assert q.get("J1").state == "cancelled"  # type: ignore[union-attr]
