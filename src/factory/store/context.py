"""Native handoff and finding storage for NullContext (and system handoffs under CtxkitContext)."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from factory.models import Finding, Handoff
from factory.store.db import Database


class ContextRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- handoffs
    def add_handoff(self, project: str, h: Handoff) -> None:
        assert h.id and h.created, "handoff needs id and created"
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO handoffs(project, id, subject, from_role, to_role, status, created, body)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    project,
                    h.id,
                    h.subject,
                    h.from_role,
                    h.to_role,
                    h.status,
                    h.created.isoformat(),
                    h.model_dump_json(by_alias=True),
                ),
            )

    def handoffs(self, project: str, subject: str) -> list[Handoff]:
        rows = self.db.query(
            "SELECT body FROM handoffs WHERE project=? AND subject=? ORDER BY seq", (project, subject)
        )
        return [Handoff.model_validate_json(r["body"]) for r in rows]

    def count_handoffs(self, project: str, subject: str) -> int:
        return int(
            self.db.query("SELECT count(*) FROM handoffs WHERE project=? AND subject=?", (project, subject))[
                0
            ][0]
        )

    # -- findings
    def finding(self, project: str, fid: str) -> tuple[Finding, str | None] | None:
        rows = self.db.query("SELECT * FROM findings WHERE project=? AND id=?", (project, fid))
        return (_finding(rows[0]), rows[0]["claim"]) if rows else None

    def put_finding(self, project: str, f: Finding, *, claim: str | None, now: datetime) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO findings(project, id, subject, sev, ref, at, msg, state, rounds, source, claim,"
                " updated, opened_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(project, id) DO UPDATE SET"
                " subject=excluded.subject, sev=excluded.sev, ref=excluded.ref, at=excluded.at,"
                " msg=excluded.msg, state=excluded.state, rounds=excluded.rounds, source=excluded.source,"
                " claim=excluded.claim, updated=excluded.updated, opened_by=excluded.opened_by",
                (
                    project,
                    f.id,
                    f.subject,
                    f.sev,
                    f.ref,
                    f.at,
                    f.msg,
                    f.state,
                    f.rounds,
                    f.source,
                    claim,
                    now.isoformat(),
                    f.opened_by,
                ),
            )

    def findings(self, project: str, subject: str) -> list[tuple[Finding, str | None]]:
        rows = self.db.query(
            "SELECT * FROM findings WHERE project=? AND subject=? ORDER BY updated, id", (project, subject)
        )
        return [(_finding(r), r["claim"]) for r in rows]


def _finding(r: sqlite3.Row) -> Finding:
    d = dict(r)
    d.pop("project", None)
    d.pop("claim", None)
    d.pop("updated", None)
    return Finding.model_validate(d)
