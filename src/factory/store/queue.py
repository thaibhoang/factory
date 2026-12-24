"""Durable queue tables (queue block): jobs, control flags, task merges. All queue SQL lives here."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from factory.models import Job
from factory.store.db import Database

_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"
_NEXT_SEQ = "seq=(SELECT COALESCE(MAX(seq), 0) + 1 FROM queue_jobs), "  # settle/cancel/reap: next number
_COLS = (
    "id, kind, project, subject, role, payload, state, attempts, max_attempts, not_before, priority,"
    " idempotency_key, lease_owner, lease_until, last_error"
)


def ts(dt: datetime) -> str:
    """Sortable text timestamp (UTC, microseconds)."""
    return dt.astimezone(UTC).strftime(_FMT)


def _dt(s: str | None) -> datetime | None:
    return datetime.strptime(s, _FMT).replace(tzinfo=UTC) if s else None


def _job(r: sqlite3.Row) -> Job:
    return Job(
        id=r["id"],
        kind=r["kind"],
        project=r["project"],
        subject=r["subject"],
        role=r["role"],
        payload=json.loads(r["payload"]),
        state=r["state"],
        attempts=r["attempts"],
        max_attempts=r["max_attempts"],
        not_before=_dt(r["not_before"]),
        priority=r["priority"],
        idempotency_key=r["idempotency_key"],
        lease_owner=r["lease_owner"],
        lease_until=_dt(r["lease_until"]),
        last_error=r["last_error"],
    )


@dataclass(frozen=True)
class LeaseCounts:
    """Jobs currently leased: total, per project, per kind."""

    total: int
    project: Counter[str]
    kind: Counter[str]


class QueueRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- jobs
    def insert(self, job: Job, now: datetime) -> Job | None:
        """Insert unless the idempotency key exists (→ the stored job). None: the id is taken (other key)."""
        with self.db.tx() as c:
            c.execute(
                f"INSERT INTO queue_jobs({_COLS}, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (
                    job.id,
                    job.kind,
                    job.project,
                    job.subject,
                    job.role,
                    json.dumps(job.payload),
                    "queued",
                    0,
                    job.max_attempts,
                    ts(job.not_before) if job.not_before else None,
                    job.priority,
                    job.idempotency_key,
                    None,
                    None,
                    None,
                    ts(now),
                    ts(now),
                ),
            )
            if job.idempotency_key:
                r = c.execute(
                    f"SELECT {_COLS} FROM queue_jobs WHERE idempotency_key=?", (job.idempotency_key,)
                ).fetchone()
            else:
                r = c.execute(f"SELECT {_COLS} FROM queue_jobs WHERE id=?", (job.id,)).fetchone()
            return _job(r) if r else None

    def get(self, job_id: str) -> Job | None:
        rows = self.db.query(f"SELECT {_COLS} FROM queue_jobs WHERE id=?", (job_id,))
        return _job(rows[0]) if rows else None

    def get_by_key(self, key: str) -> Job | None:
        rows = self.db.query(f"SELECT {_COLS} FROM queue_jobs WHERE idempotency_key=?", (key,))
        return _job(rows[0]) if rows else None

    def jobs(self, *, state: str | None = None, project: str | None = None, limit: int = 1000) -> list[Job]:
        sql = f"SELECT {_COLS} FROM queue_jobs WHERE (? IS NULL OR state=?) AND (? IS NULL OR project=?)"
        rows = self.db.query(sql + " ORDER BY id LIMIT ?", (state, state, project, project, limit))
        return [_job(r) for r in rows]

    def live(self, project: str | None = None) -> list[Job]:
        """All queued and leased jobs (no limit: they are what the factory still has to do)."""
        rows = self.db.query(
            f"SELECT {_COLS} FROM queue_jobs WHERE state IN ('queued', 'leased')"
            " AND (? IS NULL OR project=?) ORDER BY id",
            (project, project),
        )
        return [_job(r) for r in rows]

    def subject_jobs(self, project: str, subject_like: str, *, kind: str, role: str | None) -> list[Job]:
        """Jobs of a kind (and role unless None) whose subject matches a LIKE pattern (a feature's tasks)."""
        rows = self.db.query(
            f"SELECT {_COLS} FROM queue_jobs WHERE project=? AND subject LIKE ? AND kind=?"
            " AND (? IS NULL OR role=?) ORDER BY id",
            (project, subject_like, kind, role, role),
        )
        return [_job(r) for r in rows]

    def reap(self, now: datetime) -> list[Job]:
        """Expired leases → queued again (or dead when out of attempts). Returns the reaped jobs."""
        with self.db.tx() as c:
            rows = c.execute(
                "UPDATE queue_jobs SET "
                + _NEXT_SEQ
                + " state = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'queued' END,"
                " last_error='lease expired (owner ' || COALESCE(lease_owner, '?') || ')',"
                " lease_owner=NULL, lease_until=NULL, updated_at=?"
                f" WHERE state='leased' AND lease_until <= ? RETURNING {_COLS}",
                (ts(now), ts(now)),
            ).fetchall()
            return [_job(r) for r in rows]

    def candidates(
        self,
        kinds: list[str],
        now: datetime,
        *,
        limit: int,
        offset: int = 0,
        skip_projects: list[str] | tuple[str, ...] = (),
        skip_kinds: list[str] | tuple[str, ...] = (),
    ) -> list[Job]:
        """Ready queued jobs in lease order (priority, not_before, id), minus projects/kinds at limit."""
        kinds = [k for k in kinds if k not in skip_kinds]
        if not kinds:
            return []
        km, pm = ",".join("?" * len(kinds)), ",".join("?" * len(skip_projects))
        rows = self.db.query(
            f"SELECT {_COLS} FROM queue_jobs WHERE state='queued' AND kind IN ({km})"
            f" AND project NOT IN ({pm}) AND (not_before IS NULL OR not_before <= ?)"
            " ORDER BY priority DESC, not_before, id LIMIT ? OFFSET ?",
            (*kinds, *skip_projects, ts(now), limit, offset),
        )
        return [_job(r) for r in rows]

    def take(self, job_id: str, owner: str, until: datetime, now: datetime) -> Job | None:
        """The lease itself: one UPDATE … RETURNING, only if the job is still queued."""
        with self.db.tx() as c:
            r = c.execute(
                "UPDATE queue_jobs SET state='leased', attempts=attempts+1, lease_owner=?, lease_until=?,"
                f" updated_at=? WHERE id=? AND state='queued' RETURNING {_COLS}",
                (owner, ts(until), ts(now), job_id),
            ).fetchone()
            return _job(r) if r else None

    def leased_counts(self) -> LeaseCounts:
        rows = self.db.query(
            "SELECT project, kind, COUNT(*) AS n FROM queue_jobs WHERE state='leased' GROUP BY project, kind"
        )
        project: Counter[str] = Counter()
        kind: Counter[str] = Counter()
        for r in rows:
            project[r["project"]] += r["n"]
            kind[r["kind"]] += r["n"]
        return LeaseCounts(total=sum(project.values()), project=project, kind=kind)

    def leased_on(self, project: str, subject: str) -> str | None:
        """Id of a leased job on (project, subject), if any."""
        rows = self.db.query(
            "SELECT id FROM queue_jobs WHERE state='leased' AND project=? AND subject=? LIMIT 1",
            (project, subject),
        )
        return str(rows[0]["id"]) if rows else None

    def heartbeat(self, job_id: str, owner: str, until: datetime, now: datetime) -> bool:
        with self.db.tx() as c:
            n = c.execute(
                "UPDATE queue_jobs SET lease_until=?, updated_at=?"
                " WHERE id=? AND state='leased' AND lease_owner=?",
                (ts(until), ts(now), job_id, owner),
            ).rowcount
            return n == 1

    def settle(
        self,
        job_id: str,
        owner: str | None,
        state: str,
        now: datetime,
        *,
        error: str | None = None,
        not_before: datetime | None = None,
        refund: bool = False,
    ) -> bool:
        """Leased job → `state`. With `owner`, only if that owner still holds the lease.
        `refund`: the attempt does not count."""
        with self.db.tx() as c:
            n = c.execute(
                "UPDATE queue_jobs SET "
                + _NEXT_SEQ
                + "state=?, last_error=COALESCE(?, last_error), not_before=COALESCE(?,"
                " not_before), attempts=attempts-?, lease_owner=NULL, lease_until=NULL, updated_at=?"
                " WHERE id=? AND state='leased' AND (? IS NULL OR lease_owner=?)",
                (
                    state,
                    error,
                    ts(not_before) if not_before else None,
                    int(refund),
                    ts(now),
                    job_id,
                    owner,
                    owner,
                ),
            ).rowcount
            return n == 1

    def cancel(self, job_id: str, now: datetime) -> bool:
        with self.db.tx() as c:
            n = c.execute(
                "UPDATE queue_jobs SET "
                + _NEXT_SEQ
                + "state='cancelled', lease_owner=NULL, lease_until=NULL, updated_at=?"
                " WHERE id=? AND state IN ('queued', 'leased')",
                (ts(now), job_id),
            ).rowcount
            return n == 1

    def state_counts(self) -> dict[str, int]:
        rows = self.db.query("SELECT state, COUNT(*) AS n FROM queue_jobs GROUP BY state")
        return {r["state"]: r["n"] for r in rows}

    # -- control flags
    def get_flag(self, key: str) -> str | None:
        rows = self.db.query("SELECT value FROM queue_control WHERE key=?", (key,))
        return str(rows[0]["value"]) if rows else None

    def set_flag(self, key: str, value: str) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO queue_control(key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # -- merges (fan-out gating)
    def record_merge(
        self, project: str, feature: str, task: str, sha: str, now: datetime, task_head: str | None = None
    ) -> None:
        """Verify passed for merge commit `sha`, which contains the task branch at `task_head`."""
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO queue_merges(project, task, feature, sha, merged_at, task_head)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(project, task) DO UPDATE SET sha=excluded.sha, merged_at=excluded.merged_at,"
                " task_head=excluded.task_head",
                (project, task, feature, sha, ts(now), task_head),
            )

    def merge_record(self, project: str, task: str) -> tuple[str, str | None] | None:
        """(merge sha, task head) of the task's verified merge."""
        rows = self.db.query(
            "SELECT sha, task_head FROM queue_merges WHERE project=? AND task=?", (project, task)
        )
        return (str(rows[0]["sha"]), rows[0]["task_head"]) if rows else None

    def live_subjects(self, project: str, subject_like: str, after_seq: int | None = None) -> set[str]:
        """Subjects (LIKE pattern) with a queued or leased stage job, or (with `after_seq`) one settled,
        cancelled or reaped after that settle sequence number."""
        rows = self.db.query(
            "SELECT DISTINCT subject FROM queue_jobs WHERE project=? AND subject LIKE ? AND kind='stage'"
            " AND (state IN ('queued', 'leased') OR (? IS NOT NULL AND seq > ?))",
            (project, subject_like, after_seq, after_seq),
        )
        return {r["subject"] for r in rows}

    def max_seq(self) -> int:
        rows = self.db.query("SELECT COALESCE(MAX(seq), 0) AS m FROM queue_jobs")
        return int(rows[0]["m"])

    def holds(self, job_id: str, owner: str, attempts: int) -> bool:
        """Fence: `owner` still holds the lease it took as attempt `attempts` (not cancelled, reaped or
        re-leased since)."""
        rows = self.db.query(
            "SELECT 1 FROM queue_jobs WHERE id=? AND state='leased' AND lease_owner=? AND attempts=?",
            (job_id, owner, attempts),
        )
        return bool(rows)

    def hold_features(self, kinds: list[str]) -> set[tuple[str, str]]:
        """(project, subject) of queued jobs a merge hold may apply to: dev on a task, pm on a feature."""
        km = ",".join("?" * len(kinds))
        rows = self.db.query(
            f"SELECT DISTINCT project, subject FROM queue_jobs WHERE state='queued' AND kind IN ({km})"
            " AND ((role='dev' AND subject LIKE 'T-%') OR (role='pm' AND subject LIKE 'FEAT-%'))",
            tuple(kinds),
        )
        return {(r["project"], r["subject"]) for r in rows}

    def merge_sha(self, project: str, task: str) -> str | None:
        rec = self.merge_record(project, task)
        return rec[0] if rec else None

    def merge_heads(self, project: str, feature: str) -> dict[str, str | None]:
        """task -> task head of its verified merge, for the feature's recorded tasks."""
        rows = self.db.query(
            "SELECT task, task_head FROM queue_merges WHERE project=? AND feature=?", (project, feature)
        )
        return {r["task"]: r["task_head"] for r in rows}

    def merged_tasks(self, project: str, feature: str) -> set[str]:
        return set(self.merge_heads(project, feature))
