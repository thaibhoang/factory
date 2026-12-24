"""Feature requests, human requests (the inbox) and budget grants."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from factory import events as ev
from factory.models import Event, HumanRequest, feature_of
from factory.store.db import Database

SPEC_CAUSE = "approve_spec"  # a spec waiting for a human; not an escalation
_TOP = "CAST(substr({col}, 6) AS INTEGER)"
READY_CAUSE = "feature_ready"  # a finished feature waiting for review and merge; not an escalation


class HumanRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- features
    def top_feature_number(self, project: str) -> int:
        """Highest FEAT number this factory has seen in the project (submitted, or run by hand)."""
        n = 0
        for table, col in (("features", "id"), ("events", "subject"), ("runs", "subject")):
            r = self.db.query(
                f"SELECT MAX({_TOP.format(col=col)}) AS n FROM {table}"
                f" WHERE project=? AND {col} LIKE 'FEAT-%'",
                (project,),
            )
            n = max(n, int(r[0]["n"] or 0))
        return n

    def seen_features(self, project: str) -> list[str]:
        """Every FEAT id the factory has seen in the project (submitted, or run by hand, also as one of its
        tasks), highest number first."""
        rows = self.db.query(
            "SELECT id AS subject FROM features WHERE project=:p"
            " UNION SELECT subject FROM events WHERE project=:p"
            " UNION SELECT subject FROM runs WHERE project=:p",
            {"p": project},
        )
        found = {f for r in rows if (f := feature_of(str(r["subject"] or "")))}
        return sorted(found, key=lambda f: (int(f.removeprefix("FEAT-")), f), reverse=True)

    def add_feature(self, project: str, fid: str, request: str, *, by: str, now: datetime) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO features(project, id, request, created_by, created_at) VALUES (?,?,?,?,?)",
                (project, fid, request, by, now.isoformat()),
            )

    def feature_request(self, project: str, fid: str) -> str | None:
        rows = self.db.query("SELECT request FROM features WHERE project=? AND id=?", (project, fid))
        return str(rows[0]["request"]) if rows else None

    # -- submit keys
    def submit_key(self, key: str) -> tuple[str, str] | None:
        """`(project, feature id)` the key created."""
        rows = self.db.query("SELECT project, feature_id FROM submit_keys WHERE key=?", (key,))
        return (str(rows[0]["project"]), str(rows[0]["feature_id"])) if rows else None

    def add_submit_key(self, key: str, project: str, fid: str, *, now: datetime) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO submit_keys(key, project, feature_id, created_at) VALUES (?,?,?,?)",
                (key, project, fid, now.isoformat()),
            )

    # -- requests
    def open_from_event(self, e: Event) -> None:
        """One open request per job: a job that escalates again (a re-run after a crash) updates its own.
        A feature gets one ready request until it is answered, and the job that finished it opens no other
        for `feature.ready` or `job.dead`."""
        cause = "dead" if e.kind == ev.JOB_DEAD else str(e.data.get("cause") or "unknown")
        reason = str(e.data.get("reason") or e.data.get("error") or "")
        data = {k: v for k, v in e.data.items() if k not in ("cause", "reason")}
        with self.db.tx() as c:
            if (
                e.kind == ev.JOB_DEAD
                and c.execute(
                    "SELECT 1 FROM human_requests WHERE job_id=? AND cause=?", (e.job_id, SPEC_CAUSE)
                ).fetchone()
            ):
                return  # the stage did its work: the spec already waits (or waited) for the human
            if (
                e.kind in (ev.FEATURE_READY, ev.JOB_DEAD)
                and c.execute(
                    "SELECT 1 FROM human_requests WHERE job_id=? AND cause=?", (e.job_id, READY_CAUSE)
                ).fetchone()
            ):
                return
            if (
                e.kind == ev.FEATURE_READY
                and c.execute(
                    "SELECT 1 FROM human_requests WHERE project=? AND subject=? AND cause=?"
                    " AND state IN ('open', 'dismissed')",
                    (e.project, e.subject, READY_CAUSE),
                ).fetchone()
            ):
                return
            c.execute(
                "INSERT INTO human_requests(id, project, subject, role, cause, reason, data, run_id, job_id,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(job_id) WHERE state = 'open' DO UPDATE SET cause=excluded.cause,"
                " reason=excluded.reason, data=excluded.data, run_id=excluded.run_id",
                (
                    "Q" + e.id.removeprefix("E"),
                    e.project,
                    e.subject or "",
                    e.role,
                    cause,
                    reason,
                    json.dumps(data, default=str),
                    e.run_id,
                    e.job_id,
                    e.ts.isoformat(),
                ),
            )

    def find(self, ref: str) -> list[HumanRequest]:
        """By exact id, else by id suffix (ids are long; the CLI shows the last characters)."""
        rows = self.db.query("SELECT * FROM human_requests WHERE id=?", (ref,))
        if not rows and len(ref) >= 4 and ref.isalnum():
            rows = self.db.query("SELECT * FROM human_requests WHERE id LIKE ?", (f"%{ref.upper()}",))
        return [_request(r) for r in rows]

    def requests(self, *, state: str | None = "open", project: str | None = None) -> list[HumanRequest]:
        rows = self.db.query(
            "SELECT * FROM human_requests WHERE (? IS NULL OR state=?) AND (? IS NULL OR project=?)"
            " ORDER BY created_at, id",
            (state, state, project, project),
        )
        return [_request(r) for r in rows]

    def close(self, rid: str, state: str, *, answer: str, by: str, now: datetime) -> bool:
        """open → answered | approved | dismissed. False when somebody else closed it first."""
        with self.db.tx() as c:
            n = c.execute(
                "UPDATE human_requests SET state=?, answer=?, closed_by=?, closed_at=?"
                " WHERE id=? AND state='open'",
                (state, answer, by, now.isoformat(), rid),
            ).rowcount
            return n == 1

    def set_next_job(self, rid: str, job_id: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE human_requests SET next_job_id=? WHERE id=?", (job_id, rid))

    def answers(self, project: str, subject: str) -> list[HumanRequest]:
        """Answers that bind work on `subject`: its own and, for a task, its feature's (oldest first)."""
        rows = self.db.query(
            "SELECT * FROM human_requests WHERE project=? AND subject IN (?, ?)"
            " AND state IN ('answered', 'approved')"
            " AND answer <> '' ORDER BY closed_at, id",
            (project, subject, feature_of(subject) or subject),
        )
        return [_request(r) for r in rows]

    def spec_approved(self, project: str, feature: str) -> bool:
        """The newest approval request of the feature was approved (a rewritten spec needs a new one)."""
        rows = self.db.query(
            "SELECT state FROM human_requests WHERE project=? AND subject=? AND cause=?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (project, feature, SPEC_CAUSE),
        )
        return bool(rows) and rows[0]["state"] == "approved"

    # -- budget grants
    def grant(
        self, level: str, key: str, day: str, usd: float, *, request_id: str | None, now: datetime
    ) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO budget_grants(level, key, day, usd, request_id, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (level, key, day, usd, request_id, now.isoformat()),
            )

    def granted(self, level: str, key: str, day: str) -> float:
        r = self.db.query(
            "SELECT COALESCE(SUM(usd), 0) AS usd FROM budget_grants"
            " WHERE level=? AND key=? AND day IN ('', ?)",
            (level, key, day),
        )
        return float(r[0]["usd"])


def _request(r: sqlite3.Row) -> HumanRequest:
    d: dict[str, Any] = dict(r)
    d["data"] = json.loads(d["data"])
    return HumanRequest.model_validate(d)
