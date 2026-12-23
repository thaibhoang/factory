"""Cost repository (group cost): per-run spend rows and the inputs of budgets and model routing."""

from __future__ import annotations

from dataclasses import dataclass

from factory.store.db import Database


@dataclass(frozen=True)
class RunCost:
    run_id: str
    project: str
    subject: str
    feature: str | None
    role: str
    model: str
    day: str  # YYYY-MM-DD in the configured budget time zone
    ts: str
    reported_usd: float
    computed_usd: float | None
    cost_usd: float  # what budgets count


@dataclass(frozen=True)
class Spent:
    task: float
    feature: float
    project_day: float
    global_day: float


class CostRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def record(self, c: RunCost) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO run_costs(run_id, project, subject, feature, role, model, day, ts,"
                " reported_usd, computed_usd, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    c.run_id,
                    c.project,
                    c.subject,
                    c.feature,
                    c.role,
                    c.model,
                    c.day,
                    c.ts,
                    c.reported_usd,
                    c.computed_usd,
                    c.cost_usd,
                ),
            )

    def get(self, run_id: str) -> RunCost | None:
        rows = self.db.query("SELECT * FROM run_costs WHERE run_id=?", (run_id,))
        return RunCost(**dict(rows[0])) if rows else None

    def spent(self, project: str, subject: str, feature: str | None, day: str) -> Spent:
        """Spend of the task `subject`, of `feature` (feature + its tasks), of the project today, of all
        projects today — one aggregate query."""
        r = self.db.query(
            "SELECT"
            " COALESCE(SUM(CASE WHEN project=:p AND subject=:s THEN cost_usd END), 0) AS task,"
            " COALESCE(SUM(CASE WHEN project=:p AND feature=:f THEN cost_usd END), 0) AS feature,"
            " COALESCE(SUM(CASE WHEN project=:p AND day=:d THEN cost_usd END), 0) AS project_day,"
            " COALESCE(SUM(CASE WHEN day=:d THEN cost_usd END), 0) AS global_day"
            " FROM run_costs WHERE day=:d OR (project=:p AND subject=:s) OR (project=:p AND feature=:f)",
            {"p": project, "s": subject, "f": feature, "d": day},
        )[0]
        return Spent(r["task"], r["feature"], r["project_day"], r["global_day"])

    def warned(self, level: str, key: str, day: str) -> bool:
        """A `budget.warning` was already emitted today for this level and key."""
        return bool(
            self.db.query(
                "SELECT 1 FROM events WHERE kind='budget.warning' AND json_extract(data, '$.level')=?"
                " AND json_extract(data, '$.key')=? AND json_extract(data, '$.day')=? LIMIT 1",
                (level, key, day),
            )
        )

    def verify_fail_streak(self, project: str, subject: str, limit: int = 20) -> int:
        """Accepted handoffs on `subject` that are `verify_failed`, counted back from the latest one."""
        rows = self.db.query(
            "SELECT json_extract(data, '$.status') AS status FROM events"
            " WHERE project=? AND subject=? AND kind='handoff.accepted' ORDER BY seq DESC LIMIT ?",
            (project, subject, limit),
        )
        n = 0
        for r in rows:
            if r["status"] != "verify_failed":
                break
            n += 1
        return n

    def last_run_status(self, project: str, subject: str, role: str) -> str | None:
        """Status of the latest finished run of `role` on `subject`."""
        rows = self.db.query(
            "SELECT status FROM runs WHERE project=? AND subject=? AND role=? AND finished_at IS NOT NULL"
            " ORDER BY started_at DESC, id DESC LIMIT 1",
            (project, subject, role),
        )
        return str(rows[0]["status"]) if rows else None
