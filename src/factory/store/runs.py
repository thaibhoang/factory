"""Run rows: one per agent invocation."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from factory.models import AgentResult, RunPlan
from factory.store.db import Database

# runs of a feature and its tasks; parameters: `_feature_params`. One rule, so timeline costs add up.
_OF_FEATURE = "project=? AND (subject=? OR subject GLOB ?)"


def _feature_params(project: str, feature: str) -> tuple[str, str, str]:
    return project, feature, f"T-{feature.removeprefix('FEAT-')}-*"


_Rows = list[dict[str, Any]]  # `RunRepo.list` hides the builtin inside the class


class RunRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def start(
        self,
        plan: RunPlan,
        *,
        job_id: str | None,
        started_at: datetime,
        pack_hash: str | None = None,
        pack_tokens: int | None = None,
    ) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO runs(id, project, role, subject, job_id, attempt, model, effort, pack_hash,"
                " pack_tokens, labels, started_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    plan.run_id,
                    plan.project.name,
                    plan.role,
                    plan.subject,
                    job_id,
                    plan.attempt,
                    plan.model,
                    plan.effort,
                    pack_hash,
                    pack_tokens,
                    json.dumps(plan.labels),
                    started_at.isoformat(),
                ),
            )

    def finish(self, run_id: str, result: AgentResult, *, finished_at: datetime) -> None:
        u = result.usage
        with self.db.tx() as c:
            c.execute(
                "UPDATE runs SET status=?, exit_code=?, kill_reason=?, session_id=?, transcript_path=?,"
                " input_tokens=?, output_tokens=?, cache_read_tokens=?, cache_write_tokens=?, cost_usd=?,"
                " num_turns=?, model_used=?, usage_estimated=?, finished_at=? WHERE id=?",
                (
                    result.status,
                    result.exit_code,
                    result.kill_reason,
                    result.session_id,
                    str(result.transcript_path) if result.transcript_path else None,
                    u.input_tokens,
                    u.output_tokens,
                    u.cache_read_tokens,
                    u.cache_write_tokens,
                    u.cost_usd,
                    u.num_turns,
                    result.model,
                    int(result.usage_estimated),
                    finished_at.isoformat(),
                    run_id,
                ),
            )

    def set_handoff(self, run_id: str, handoff_id: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE runs SET handoff_id=? WHERE id=?", (handoff_id, run_id))

    def get(self, run_id: str) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM runs WHERE id=?", (run_id,))
        return dict(rows[0]) if rows else None

    def feature_cost(self, project: str, feature: str) -> float:
        """Reported spend of a feature and its tasks."""
        r = self.db.query(
            f"SELECT COALESCE(SUM(cost_usd), 0) AS usd FROM runs WHERE {_OF_FEATURE}",
            _feature_params(project, feature),
        )
        return float(r[0]["usd"])

    def feature_runs(self, project: str, feature: str) -> _Rows:
        """Runs of a feature and its tasks, oldest first."""
        rows = self.db.query(
            f"SELECT * FROM runs WHERE {_OF_FEATURE} ORDER BY started_at, id",
            _feature_params(project, feature),
        )
        return [dict(r) for r in rows]

    def list(self, project: str | None = None, subject: str | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM runs WHERE 1=1", []
        if project:
            sql += " AND project=?"
            params.append(project)
        if subject:
            sql += " AND subject=?"
            params.append(subject)
        return [dict(r) for r in self.db.query(sql + " ORDER BY started_at, id", tuple(params))]
