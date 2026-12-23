"""`SqliteQueue`: the durable JobQueue (provider `sqlite`), shared by every worker process on one DB."""

from __future__ import annotations

import logging
import random
from datetime import timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from factory.ids import new_id
from factory.models import TASK_RE, Job, feature_of
from factory.ports import Clock
from factory.queue.fanout import FanoutError, admissible, decl_from_payload
from factory.store.queue import LeaseCounts, QueueRepo

log = logging.getLogger(__name__)

PAUSED = "paused"
SCAN = 200  # candidates looked at per lease (limits / fan-out may skip some)


class QueueConfig(BaseModel):
    """Config section `queue:`."""

    model_config = ConfigDict(extra="forbid")

    kind: str = "memory"  # provider choice: `sqlite` selects SqliteQueue (core default: memory)
    workers: int = Field(1, ge=1)  # worker threads per `factory worker` process
    lease_s: float = Field(300, gt=0)  # renewed by heartbeats; a crashed worker's job is re-leased after it
    heartbeat_s: float = Field(60, gt=0)
    poll_s: float = Field(2, gt=0)
    max_concurrent: int | None = Field(4, ge=1)  # leased jobs across all workers
    max_per_project: int | None = Field(None, ge=1)  # default per project
    project_limits: dict[str, int] = Field(default_factory=dict)  # per project override
    kind_limits: dict[str, int] = Field(default_factory=dict)  # per job kind
    backoff_base_s: float = Field(5, ge=0)
    backoff_max_s: float = Field(900, ge=0)
    jitter: float = Field(0.25, ge=0, le=1)  # backoff *= 1 + jitter * U[0, 1)
    worktrees: bool = True  # per-feature / per-task worktrees + merge queue
    worktrees_dir: Path | None = None  # default: <state_dir>/wt
    fanout: bool = True  # gate parallel dev tasks by declared files (needs worktrees: merges unlock batches)
    merge_verify: list[str] = Field(default_factory=lambda: ["make", "verify"])  # fallback without verify


class SqliteQueue:
    def __init__(
        self, repo: QueueRepo, clock: Clock, cfg: QueueConfig | None = None, rng: random.Random | None = None
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.cfg = cfg or QueueConfig()
        self.rng = rng or random.Random()

    # -- JobQueue port
    def enqueue(self, job: Job) -> Job:
        if not job.id:
            job = job.model_copy(update={"id": new_id("J", self.clock.now())})
        return self.repo.insert(job, self.clock.now())

    def lease(self, owner: str, kinds: list[str], lease_s: float) -> Job | None:
        """Atomic (one BEGIN IMMEDIATE): reap, limits, fan-out gating, then one UPDATE … RETURNING."""
        if self.paused():
            return None
        now = self.clock.now()
        with self.repo.db.tx():
            self.repo.reap(now)
            counts = self.repo.leased_counts()
            if self.cfg.max_concurrent is not None and counts.total >= self.cfg.max_concurrent:
                return None
            for job in self.repo.candidates(kinds, now, SCAN):
                if self._admit(job, counts):
                    return self.repo.take(job.id, owner, now + timedelta(seconds=lease_s), now)
        return None

    def complete(self, job_id: str, *, owner: str | None = None) -> None:
        if not self.repo.settle(job_id, owner, "done", self.clock.now()):
            log.warning("complete(%s): not leased%s", job_id, f" by {owner}" if owner else "")

    def fail(self, job_id: str, error: str, *, retry: bool, owner: str | None = None) -> None:
        now = self.clock.now()
        with self.repo.db.tx():
            job = self.repo.get(job_id)
            if job is None or job.state != "leased" or (owner is not None and job.lease_owner != owner):
                log.warning("fail(%s): not leased%s", job_id, f" by {owner}" if owner else "")
                return
            if retry and job.attempts < job.max_attempts:
                at = now + timedelta(seconds=self.backoff_s(job.attempts))
                self.repo.settle(job_id, owner, "queued", now, error=error[:2000], not_before=at)
            else:
                self.repo.settle(job_id, owner, "dead" if retry else "failed", now, error=error[:2000])

    # -- durable extras
    def heartbeat(self, job_id: str, owner: str, lease_s: float) -> bool:
        """Extend the lease; False when `owner` no longer holds it."""
        now = self.clock.now()
        return self.repo.heartbeat(job_id, owner, now + timedelta(seconds=lease_s), now)

    def cancel(self, job_id: str) -> bool:
        return self.repo.cancel(job_id, self.clock.now())

    def reap(self) -> list[str]:
        return self.repo.reap(self.clock.now())

    def backoff_s(self, attempts: int) -> float:
        base = self.cfg.backoff_base_s * 2 ** max(attempts - 1, 0)
        return min(base, self.cfg.backoff_max_s) * (1 + self.cfg.jitter * self.rng.random())

    def pause(self) -> None:
        self.repo.set_flag(PAUSED, "1")

    def resume(self) -> None:
        self.repo.set_flag(PAUSED, "0")

    def paused(self) -> bool:
        return self.repo.get_flag(PAUSED) == "1"

    def get(self, job_id: str) -> Job | None:
        return self.repo.get(job_id)

    def jobs(self, *, state: str | None = None) -> list[Job]:
        return self.repo.jobs(state=state)

    def status(self) -> dict[str, object]:
        c = self.repo.leased_counts()
        return {
            "paused": self.paused(),
            "states": self.repo.state_counts(),
            "leased_by_project": dict(c.project),
            "leased_by_kind": dict(c.kind),
        }

    # -- admission
    def _admit(self, job: Job, counts: LeaseCounts) -> bool:
        plimit = self.cfg.project_limits.get(job.project, self.cfg.max_per_project)
        if plimit is not None and counts.project[job.project] >= plimit:
            return False
        klimit = self.cfg.kind_limits.get(job.kind)
        if klimit is not None and counts.kind[job.kind] >= klimit:
            return False
        return not (self.cfg.fanout and self.cfg.worktrees and self._held_by_fanout(job))

    def _held_by_fanout(self, job: Job) -> bool:
        """A dev task waits until the tasks of earlier batches of its feature are merged."""
        m = TASK_RE.match(job.subject)
        if job.kind != "stage" or job.role != "dev" or m is None:
            return False
        feature = feature_of(job.subject)
        assert feature is not None
        siblings = self.repo.subject_jobs(job.project, f"T-{m.group(1)}-%", kind="stage", role="dev")
        decls = {j.subject: decl_from_payload(j.subject, j.payload) for j in siblings}  # latest payload wins
        try:
            return not admissible(job.subject, decls.values(), self.repo.merged_tasks(job.project, feature))
        except FanoutError as e:  # a cycle would hold every task forever: run in id order instead
            log.warning("fan-out of %s: %s", feature, e)
            return False
