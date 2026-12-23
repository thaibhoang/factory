"""Event log (append only)."""

from __future__ import annotations

import builtins
import json
from datetime import datetime

from factory.models import Event
from factory.store.db import Database


class EventRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def insert(self, e: Event) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO events(id, ts, kind, project, subject, role, run_id, job_id, data)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    e.id,
                    e.ts.isoformat(),
                    e.kind,
                    e.project,
                    e.subject,
                    e.role,
                    e.run_id,
                    e.job_id,
                    json.dumps(e.data, default=str),
                ),
            )

    def subject_tree(self, project: str, subject: str, kinds: list[str]) -> list[Event]:
        """Events of `kinds` on `subject` and, for a feature `FEAT-NNN`, on its tasks `T-NNN-*`, in order."""
        sql = (
            f"SELECT * FROM events WHERE project=? AND kind IN ({','.join('?' * len(kinds))}) AND (subject=?"
        )
        params = [project, *kinds, subject]
        if subject.startswith("FEAT-"):
            sql += " OR subject LIKE ? ESCAPE '\\'"
            num = subject[len("FEAT-") :].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"T-{num}-%")
        return self._rows(sql + ") ORDER BY seq", tuple(params))

    def list(
        self,
        *,
        kind: str | None = None,
        project: str | None = None,
        subject: str | None = None,
        run_id: str | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        sql, params = "SELECT * FROM events WHERE 1=1", []
        for col, val in (("kind", kind), ("project", project), ("subject", subject), ("run_id", run_id)):
            if val is not None:
                sql += f" AND {col}=?"
                params.append(val)
        sql += " ORDER BY seq"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self._rows(sql, tuple(params))

    def _rows(self, sql: str, params: tuple[object, ...]) -> builtins.list[Event]:
        return [
            Event(
                id=r["id"],
                ts=datetime.fromisoformat(r["ts"]),
                kind=r["kind"],
                project=r["project"],
                subject=r["subject"],
                role=r["role"],
                run_id=r["run_id"],
                job_id=r["job_id"],
                data=json.loads(r["data"]),
            )
            for r in self.db.query(sql, params)
        ]
