"""Minimal worker loop: lease → run_stage → complete/fail. The queue block may replace its internals."""

from __future__ import annotations

import logging
import os
import socket

from factory import events as ev
from factory.config import FactoryConfig
from factory.models import StageResult
from factory.orchestrator import Orchestrator
from factory.ports import Outage

log = logging.getLogger(__name__)

POLL_S = 2.0


def lease_seconds(cfg: FactoryConfig) -> float:
    """Long enough for the slowest role plus one fix-up run."""
    longest = max((r.timeout_s for r in cfg.roles.values()), default=3600.0)
    return 2 * longest + 60


def owner_name() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def run_next(orch: Orchestrator, owner: str | None = None) -> tuple[bool, StageResult | None]:
    """Lease and run one stage job → (leased, result). result is None when the stage crashed (job retried)."""
    s = orch.s
    job = s.queue.lease(owner or owner_name(), ["stage"], lease_seconds(orch.cfg))
    if job is None:
        return False, None
    orch.emit(
        ev.JOB_LEASED,
        project=job.project,
        subject=job.subject,
        role=job.role,
        job_id=job.id,
        attempt=job.attempts,
    )
    try:
        res = orch.run_stage(job)
    except Outage as e:
        until = s.queue.postpone(job.id, e.info)
        log.warning("paused until %s: %s", until.isoformat(timespec="minutes"), e)
        orch.emit(
            ev.FACTORY_PAUSED,
            project=job.project,
            subject=job.subject,
            role=job.role,
            job_id=job.id,
            outage=e.info.kind,
            reason=e.info.reason,
            until=until.isoformat(),
        )
        return True, None
    except Exception as e:
        log.exception("stage job %s crashed", job.id)
        s.queue.fail(job.id, f"{type(e).__name__}: {e}", retry=True)
        orch.emit(
            ev.JOB_FAILED,
            project=job.project,
            subject=job.subject,
            role=job.role,
            job_id=job.id,
            error=f"{type(e).__name__}: {e}"[:500],
        )
        return True, None
    s.queue.complete(job.id)
    orch.emit(
        ev.JOB_DONE,
        project=job.project,
        subject=job.subject,
        role=job.role,
        job_id=job.id,
        status=res.status,
        next_role=res.next_role,
    )
    return True, res


class SimpleWorker:
    """Core `worker` provider: runs jobs in the worktree given by the payload (or the project repo)."""

    def work(self, orch: Orchestrator, *, once: bool = False, max_jobs: int | None = None) -> int:
        return work(orch, once=once, max_jobs=max_jobs)


def work(orch: Orchestrator, *, once: bool = False, max_jobs: int | None = None) -> int:
    """Lease/run loop (`once`: at most one job, then return). Returns the number of jobs leased."""
    n = 0
    while max_jobs is None or n < max_jobs:
        leased, _ = run_next(orch)
        n += int(leased)
        if once:
            break
        if not leased:
            orch.s.clock.sleep(POLL_S)
    return n
