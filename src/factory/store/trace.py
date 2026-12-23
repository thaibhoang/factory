"""Trace repository (group cost): transcript summaries per run and the metric queries (SQL aggregates)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from factory.store.db import Database

# A run's cost: what the cost plugin counted, else what the runner reported.
_COST = "COALESCE(c.cost_usd, r.cost_usd)"
_FEATURE = (
    "CASE WHEN r.subject LIKE 'FEAT-%' THEN r.subject WHEN r.subject LIKE 'T-%-%'"
    " THEN 'FEAT-' || substr(r.subject, 3, instr(substr(r.subject, 3), '-') - 1) END"
)
GROUP_BY: dict[str, str] = {
    "role": "r.role",
    "model": "COALESCE(r.model_used, r.model)",
    "feature": _FEATURE,
    "task": "CASE WHEN r.subject LIKE 'T-%' THEN r.subject END",
    "day": "COALESCE(c.day, substr(r.started_at, 1, 10))",
}
GATES = ("gate_spec", "gate_plan", "gate_code", "qa")
AUTHORS = ("dev", "qa", "ba", "pm", "tech")
_RUN_COLS = (
    "COUNT(*) AS runs,"
    f" ROUND(COALESCE(SUM({_COST}), 0), 6) AS cost_usd,"
    " ROUND(COALESCE(SUM(r.cost_usd), 0), 6) AS reported_usd,"
    " ROUND(COALESCE(SUM(c.computed_usd), 0), 6) AS computed_usd,"
    " COALESCE(SUM(r.input_tokens), 0) AS input_tokens,"
    " COALESCE(SUM(r.output_tokens), 0) AS output_tokens,"
    " COALESCE(SUM(r.cache_read_tokens), 0) AS cache_read_tokens,"
    " COALESCE(SUM(r.cache_write_tokens), 0) AS cache_write_tokens,"
    " COALESCE(SUM(r.num_turns), 0) AS turns"
)
_RUNS = "FROM runs r LEFT JOIN run_costs c ON c.run_id = r.id WHERE r.started_at >= :since"


def _in(values: tuple[str, ...]) -> str:
    return "(" + ",".join(f"'{v}'" for v in values) + ")"  # constants only, never user input


class TraceRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def record(
        self,
        run_id: str,
        *,
        turns: int,
        tools: dict[str, int],
        tool_input_bytes: int,
        tool_result_bytes: int,
    ) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO run_traces(run_id, turns, tool_calls, tools, tool_input_bytes,"
                " tool_result_bytes) VALUES (?,?,?,?,?,?)",
                (
                    run_id,
                    turns,
                    sum(tools.values()),
                    json.dumps(tools, sort_keys=True),
                    tool_input_bytes,
                    tool_result_bytes,
                ),
            )

    def get(self, run_id: str) -> dict[str, Any] | None:
        rows = self.db.query("SELECT * FROM run_traces WHERE run_id=?", (run_id,))
        if not rows:
            return None
        d = dict(rows[0])
        d["tools"] = json.loads(d["tools"])
        return d

    def run_cost(self, run_id: str) -> dict[str, Any] | None:
        rows = self.db.query(
            "SELECT r.*, c.computed_usd, c.cost_usd AS counted_usd"
            " FROM runs r LEFT JOIN run_costs c ON c.run_id = r.id WHERE r.id=?",
            (run_id,),
        )
        return dict(rows[0]) if rows else None

    def cost_by(self, by: str, since: str = "") -> list[dict[str, Any]]:
        key = GROUP_BY[by]  # KeyError for an unknown grouping (the CLI validates it)
        sql = f"SELECT {key} AS key, {_RUN_COLS} {_RUNS} GROUP BY 1 ORDER BY cost_usd DESC, key"
        return [dict(r) for r in self.db.query(sql, {"since": since})]

    def totals(self, since: str = "") -> dict[str, Any]:
        return dict(self.db.query(f"SELECT {_RUN_COLS} {_RUNS}", {"since": since})[0])

    def metrics(self, since: str = "") -> dict[str, Any]:
        q = self.db.query
        p: dict[str, object] = {"since": since}
        first_pass = {
            r["role"]: round(r["ok"] / r["n"], 4)
            for r in q(
                "SELECT role, COUNT(*) AS n,"
                " SUM(json_extract(data, '$.status') IN ('approved', 'done')) AS ok FROM ("
                " SELECT role, data, ts,"
                " ROW_NUMBER() OVER (PARTITION BY project, subject, role ORDER BY seq) AS rn"
                f" FROM events WHERE kind = 'handoff.accepted' AND role IN {_in(GATES)})"
                " WHERE rn = 1 AND ts >= :since GROUP BY role ORDER BY role",  # first ever, then the window
                p,
            )
        }
        rounds = q(
            "SELECT ROUND(AVG(n), 4) AS v FROM (SELECT e.project, json_extract(f.value, '$.id') AS fid,"
            " COUNT(*) AS n FROM events e, json_each(e.data, '$.findings') f"
            " WHERE e.kind = 'handoff.accepted' AND e.ts >= :since GROUP BY 1, 2)",
            p,
        )[0]["v"]
        esc = q(
            "SELECT SUM(kind = 'escalated') AS esc, SUM(kind = 'run.planned') AS stages,"
            " SUM(kind = 'handoff.accepted' AND role IN " + _in(AUTHORS) + ") AS authored,"
            " SUM(kind = 'handoff.accepted' AND role IN " + _in(AUTHORS) + ""
            " AND json_extract(data, '$.status') = 'verify_failed') AS vfail"
            " FROM events WHERE ts >= :since AND kind IN ('escalated', 'run.planned', 'handoff.accepted')",
            p,
        )[0]
        causes = {
            r["k"]: r["n"]
            for r in q(
                "SELECT json_extract(data, '$.cause') AS k, COUNT(*) AS n FROM events"
                " WHERE kind = 'escalated' AND ts >= :since GROUP BY 1 ORDER BY 1",
                p,
            )
        }
        loops = {
            r["k"]: r["n"]
            for r in q(
                "SELECT json_extract(data, '$.rule') AS k, COUNT(*) AS n FROM events"
                " WHERE kind = 'loop.detected' AND ts >= :since GROUP BY 1 ORDER BY 1",
                p,
            )
        }
        tok = q(
            "SELECT SUM(cache_read_tokens) AS cr,"
            " SUM(input_tokens + cache_read_tokens + cache_write_tokens) AS inp"
            " FROM runs WHERE started_at >= :since",
            p,
        )[0]
        per_ac = q(
            "WITH acs AS (SELECT project, COALESCE(json_extract(data, '$.task'), subject) AS subject,"
            " MAX(CAST(json_extract(data, '$.acs') AS INTEGER)) AS acs"
            " FROM events WHERE kind = 'task.done' AND json_extract(data, '$.acs') > 0 GROUP BY 1, 2),"
            f" spend AS (SELECT r.project, r.subject, SUM({_COST}) AS cost {_RUNS} GROUP BY 1, 2)"
            " SELECT ROUND(SUM(spend.cost) / SUM(acs.acs), 6) AS v"
            " FROM acs JOIN spend USING (project, subject)",
            p,
        )[0]["v"]
        return {
            "first_pass_approval": first_pass,
            "mean_rounds_per_finding": rounds,
            "escalation_rate": _ratio(esc["esc"], esc["stages"]),
            "escalations_by_cause": causes,
            "verify_fail_rate": _ratio(esc["vfail"], esc["authored"]),
            "loop_kills": loops,
            "cache_read_ratio": _ratio(tok["cr"], tok["inp"]),
            "cost_per_ac": per_ac,
            "tokens_per_run": self._token_percentiles(since),
        }

    def _token_percentiles(self, since: str) -> dict[str, int | None]:
        """Nearest-rank p50/p90/p99 of total tokens per run, in SQL."""
        cols = ", ".join(
            f"MAX(CASE WHEN rn = MAX(1, CAST({p} * n AS INTEGER) + ({p} * n > CAST({p} * n AS INTEGER)))"
            f" THEN t END) AS p{round(p * 100)}"
            for p in (0.5, 0.9, 0.99)
        )
        row = self.db.query(
            f"SELECT {cols} FROM (SELECT t, ROW_NUMBER() OVER (ORDER BY t) AS rn, COUNT(*) OVER () AS n FROM"
            " (SELECT input_tokens + output_tokens + cache_read_tokens + cache_write_tokens AS t"
            " FROM runs WHERE started_at >= :since))",
            {"since": since},
        )[0]
        return {k: row[k] for k in ("p50", "p90", "p99")}

    def events(self, since: str = "", run_id: str | None = None) -> Iterator[dict[str, Any]]:
        """Events in log order (export, run timeline), data decoded. Iterates a cursor outside Database's
        lock: for single-threaded callers (the CLI), not for a store shared with a running worker thread."""
        sql, params = "SELECT * FROM events WHERE ts >= ?", [since]
        if run_id is not None:
            sql += " AND run_id = ?"
            params.append(run_id)
        for r in self.db.conn.execute(sql + " ORDER BY seq", tuple(params)):  # cursor: never the whole log
            d = dict(r)
            d.pop("seq")
            d["data"] = json.loads(d["data"])
            yield d


def _ratio(a: float | None, b: float | None) -> float | None:
    return round((a or 0) / b, 4) if b else None
