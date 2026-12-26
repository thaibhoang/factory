"""Repositories of the evals + learning blocks: eval runs/results, finding occurrences, proposals."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from factory.store.db import Database

# done: qa accepted the start subject as done; human: escalated; budget: task budget spent;
# stalled: queue empty without done; max_steps: step cap hit; error: the harness itself failed
Outcome = Literal["done", "human", "budget", "stalled", "max_steps", "error"]


class EvalResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str
    passed: bool  # outcome done, must_pass green, every hidden test proven passing, no forbidden change
    outcome: Outcome
    cost_usd: float = 0.0
    tokens: int = 0  # input + output + cache read/write, summed over every agent run
    rounds: int = 0  # agent runs (stages incl. handoff fix-ups)
    wall_s: float = 0.0
    escalations: int = 0
    loop_kills: int = 0  # runs killed by an on_stream hook + loop-cap (max_visits) escalations
    verify_fails: int = 0  # after_agent.failed events
    failures: list[str] = Field(default_factory=list)  # short reasons, for humans


_RESULT_COLS = (
    "task_id, passed, outcome, cost_usd, tokens, rounds, wall_s, escalations, loop_kills, verify_fails,"
    " failures"
)


def ts_text(t: datetime) -> str:
    """Fixed-width UTC timestamp: compares correctly as text."""
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class EvalRun:
    id: str
    label: str
    config_hash: str
    git_sha: str
    suite: str
    fake: str | None
    started_at: str
    finished_at: str | None


class EvalRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def start_run(self, run: EvalRun) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO eval_runs(id, label, config_hash, git_sha, suite, fake, started_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (run.id, run.label, run.config_hash, run.git_sha, run.suite, run.fake, run.started_at),
            )

    def finish_run(self, run_id: str, finished_at: datetime) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE eval_runs SET finished_at=? WHERE id=?", (ts_text(finished_at), run_id))

    def add_result(self, run_id: str, r: EvalResult) -> None:
        with self.db.tx() as c:
            c.execute(
                f"INSERT OR REPLACE INTO eval_results(run_id, {_RESULT_COLS})"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    r.task_id,
                    int(r.passed),
                    r.outcome,
                    r.cost_usd,
                    r.tokens,
                    r.rounds,
                    r.wall_s,
                    r.escalations,
                    r.loop_kills,
                    r.verify_fails,
                    json.dumps(r.failures),
                ),
            )

    def results(self, run_id: str) -> list[EvalResult]:
        rows = self.db.query(
            f"SELECT {_RESULT_COLS} FROM eval_results WHERE run_id=? ORDER BY task_id", (run_id,)
        )
        return [
            EvalResult.model_validate(
                {**dict(r), "passed": bool(r["passed"]), "failures": json.loads(r["failures"])}
            )
            for r in rows
        ]

    def runs(self, label: str | None = None) -> list[EvalRun]:
        sql = "SELECT * FROM eval_runs"
        params: tuple[Any, ...] = ()
        if label is not None:
            sql, params = sql + " WHERE label=?", (label,)
        return [EvalRun(**dict(r)) for r in self.db.query(sql + " ORDER BY started_at, id", params)]

    def get_run(self, run_id: str) -> EvalRun | None:
        rows = self.db.query("SELECT * FROM eval_runs WHERE id=?", (run_id,))
        return EvalRun(**dict(rows[0])) if rows else None

    def latest_run(self, label: str) -> EvalRun | None:
        """Newest finished run with this label."""
        done = [r for r in self.runs(label) if r.finished_at is not None]
        return done[-1] if done else None


@dataclass(frozen=True)
class Occurrence:
    project: str
    subject: str
    finding_id: str
    signature: str
    sig_key: str
    sev: str
    source: str
    at: str
    msg: str
    ts: str


@dataclass(frozen=True)
class SignatureStats:
    signature: str
    occurrences: int
    subjects: int


@dataclass(frozen=True)
class ProposalRow:
    id: str
    signature: str
    kind: str
    status: str
    title: str
    patch: str
    path: str
    occurrences: int
    subjects: int
    created_at: str
    decided_at: str | None


class LearningRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def add_occurrence(self, o: Occurrence) -> bool:
        """Record a finding once per (project, subject, finding id). True when it was new."""
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO finding_occurrences(project, subject, finding_id, signature, sig_key,"
                " sev, source, at, msg, ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    o.project,
                    o.subject,
                    o.finding_id,
                    o.signature,
                    o.sig_key,
                    o.sev,
                    o.source,
                    o.at,
                    o.msg,
                    o.ts,
                ),
            )
            return cur.rowcount == 1

    def occurrences(self, since: datetime | None = None) -> list[Occurrence]:
        """Oldest first."""
        rows = self.db.query(
            "SELECT * FROM finding_occurrences WHERE ts >= ? ORDER BY ts, finding_id",
            (ts_text(since) if since else "",),
        )
        return [Occurrence(**dict(r)) for r in rows]

    def resign(self, o: Occurrence, signature: str, sig_key: str) -> None:
        """Move an occurrence to another signature (the way signatures are made has changed)."""
        with self.db.tx() as c:
            c.execute(
                "UPDATE finding_occurrences SET signature=?, sig_key=?"
                " WHERE project=? AND subject=? AND finding_id=?",
                (signature, sig_key, o.project, o.subject, o.finding_id),
            )

    def answer(self, request_id: str) -> tuple[str, str] | None:
        """(what was asked, what the human answered) of an answered request."""
        rows = self.db.query(
            "SELECT reason, data, answer FROM human_requests WHERE id=? AND state='answered'", (request_id,)
        )
        if not rows or not rows[0]["answer"]:
            return None
        asked = "; ".join(json.loads(rows[0]["data"] or "{}").get("questions") or [])
        return asked or str(rows[0]["reason"] or ""), str(rows[0]["answer"])

    def stats(self, since: datetime, signature: str | None = None) -> list[SignatureStats]:
        """Occurrences and distinct (project, subject) pairs per signature since `since`."""
        sql = (
            "SELECT signature, COUNT(*) AS n, COUNT(DISTINCT project || char(31) || subject) AS subjects"
            " FROM finding_occurrences WHERE ts >= ?"
        )
        params: tuple[Any, ...] = (ts_text(since),)
        if signature is not None:
            sql, params = sql + " AND signature = ?", (*params, signature)
        rows = self.db.query(sql + " GROUP BY signature ORDER BY signature", params)
        return [SignatureStats(r["signature"], r["n"], r["subjects"]) for r in rows]

    def examples(self, signature: str, since: datetime, limit: int = 3) -> list[Occurrence]:
        """Newest occurrences first."""
        rows = self.db.query(
            "SELECT * FROM finding_occurrences WHERE signature=? AND ts >= ? ORDER BY ts DESC LIMIT ?",
            (signature, ts_text(since), limit),
        )
        return [Occurrence(**dict(r)) for r in rows]

    def add_proposal(self, p: ProposalRow) -> bool:
        """One proposal per signature, ever (a rejected one is not proposed again). True when inserted."""
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO proposals(id, signature, kind, status, title, patch, path,"
                " occurrences, subjects, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    p.id,
                    p.signature,
                    p.kind,
                    p.status,
                    p.title,
                    p.patch,
                    p.path,
                    p.occurrences,
                    p.subjects,
                    p.created_at,
                ),
            )
            return cur.rowcount == 1

    def has_proposal(self, signature: str) -> bool:
        return bool(self.db.query("SELECT 1 FROM proposals WHERE signature=?", (signature,)))

    def proposal(self, proposal_id: str) -> ProposalRow | None:
        rows = self.db.query("SELECT * FROM proposals WHERE id=?", (proposal_id,))
        return ProposalRow(**dict(rows[0])) if rows else None

    def proposals(self, status: str | None = None) -> list[ProposalRow]:
        sql = "SELECT * FROM proposals"
        params: tuple[Any, ...] = ()
        if status is not None:
            sql, params = sql + " WHERE status=?", (status,)
        return [ProposalRow(**dict(r)) for r in self.db.query(sql + " ORDER BY created_at, id", params)]

    def decide(self, proposal_id: str, status: str, at: datetime) -> bool:
        """Mark a `new` proposal accepted/rejected. False when it is unknown or already decided."""
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE proposals SET status=?, decided_at=? WHERE id=? AND status='new'",
                (status, ts_text(at), proposal_id),
            )
            return cur.rowcount == 1
