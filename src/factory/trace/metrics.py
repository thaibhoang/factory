"""Report assembly over `TraceRepo` (all aggregation happens in SQL)."""

from __future__ import annotations

from typing import Any

from factory.store.trace import GROUP_BY, TraceRepo

SCHEMA = 1  # bump when a key of the `factory trace report --json` document changes
BY = tuple(GROUP_BY)


def report(repo: TraceRepo, by: str = "role", since: str = "") -> dict[str, Any]:
    if by not in GROUP_BY:
        raise ValueError(f"--by must be one of {', '.join(BY)}")
    return {
        "schema": SCHEMA,
        "by": by,
        "since": since or None,
        "rows": repo.cost_by(by, since),
        "totals": repo.totals(since),
        "metrics": repo.metrics(since),
    }


def run_timeline(repo: TraceRepo, run_id: str) -> dict[str, Any] | None:
    run = repo.run_cost(run_id)
    if run is None:
        return None
    keep = ("id", "project", "role", "subject", "model", "model_used", "status", "kill_reason", "num_turns")
    return {
        "run": {k: run[k] for k in keep}
        | {
            "reported_usd": run["cost_usd"],
            "computed_usd": run["computed_usd"],
            "cost_usd": run["counted_usd"],
        },
        "tools": repo.get(run_id),
        "events": [
            {"ts": e["ts"], "kind": e["kind"], "data": e["data"]} for e in repo.events(run_id=run_id)
        ],
    }
