"""In-process JobQueue (single process; lost on exit). The queue block provides a durable one."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

from factory.ids import new_id
from factory.models import Job, OutageInfo
from factory.outage import resume_at
from factory.ports import Clock

RETRY_BACKOFF_S = 5.0


class MemoryQueue:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, str] = {}
        self._lock = threading.Lock()
        self._hold: datetime | None = None

    def enqueue(self, job: Job) -> Job:
        with self._lock:
            if job.idempotency_key and job.idempotency_key in self._keys:
                return self._jobs[self._keys[job.idempotency_key]]
            job = job.model_copy(update={"id": job.id or new_id("J", self.clock.now()), "state": "queued"})
            self._jobs[job.id] = job
            if job.idempotency_key:
                self._keys[job.idempotency_key] = job.id
            return job

    def lease(self, owner: str, kinds: list[str], lease_s: float) -> Job | None:
        now = self.clock.now()
        with self._lock:
            if self._hold is not None and now < self._hold:
                return None
            ready = [
                j
                for j in self._jobs.values()
                if j.kind in kinds
                and (
                    (j.state == "queued" and (j.not_before is None or j.not_before <= now))
                    or (j.state == "leased" and j.lease_until is not None and j.lease_until <= now)
                )
            ]
            if not ready:
                return None
            job = min(ready, key=lambda j: (-j.priority, j.not_before or now, j.id))
            job = job.model_copy(
                update={
                    "state": "leased",
                    "attempts": job.attempts + 1,
                    "lease_owner": owner,
                    "lease_until": now + timedelta(seconds=lease_s),
                }
            )
            self._jobs[job.id] = job
            return job

    def complete(self, job_id: str) -> None:
        with self._lock:
            self._jobs[job_id] = self._jobs[job_id].model_copy(
                update={"state": "done", "lease_owner": None, "lease_until": None}
            )

    def fail(self, job_id: str, error: str, *, retry: bool) -> None:
        with self._lock:
            job = self._jobs[job_id]
            if retry and job.attempts < job.max_attempts:
                delay = RETRY_BACKOFF_S * 2 ** (job.attempts - 1)
                upd = {"state": "queued", "not_before": self.clock.now() + timedelta(seconds=delay)}
            else:
                upd = {"state": "dead" if retry else "failed"}
            self._jobs[job_id] = job.model_copy(
                update={**upd, "last_error": error[:2000], "lease_owner": None, "lease_until": None}
            )

    def postpone(self, job_id: str, info: OutageInfo) -> datetime:
        now = self.clock.now()
        if info.counts:
            self.fail(job_id, info.reason, retry=True)
        with self._lock:
            until = resume_at(info, now)
            self._hold = max(until, self._hold or until)
            if not info.counts:
                job = self._jobs[job_id]
                upd = {"state": "queued", "attempts": job.attempts - 1, "last_error": info.reason}
                self._jobs[job_id] = job.model_copy(update={**upd, "lease_owner": None, "lease_until": None})
            return self._hold

    # -- inspection (not part of the port)
    def get(self, job_id: str) -> Job:
        return self._jobs[job_id]

    def jobs(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.id)
