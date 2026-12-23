from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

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


def test_pause_stops_worker_after_current_job(qservices: tuple[FactoryConfig, Services]) -> None:
    cfg, s = qservices
    q = _q(s)
    q.enqueue(qjob(id="J1", subject="FEAT-001"))
    q.enqueue(qjob(id="J2", subject="FEAT-002"))

    def pause_then_ok(job: Job) -> StageResult:
        q.pause()  # `factory queue pause` from another process while the job runs
        return ok_result(job)

    orch = StubOrch(s, cfg, pause_then_ok)
    assert s.worker.work(orch) == 1  # no `once`/max_jobs: it returns only because of the pause
    assert q.get("J1").state == "done" and q.get("J2").state == "queued"  # type: ignore[union-attr]
    assert s.worker.work(orch) == 0
    q.resume()
    assert s.worker.work(orch, once=True) == 1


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
