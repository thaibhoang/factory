"""Today's money is what the `global_day_usd` budget check uses (FEAT-002.AC20)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory.store.cost import RunCost
from tests.cost.helpers import build

# 20:00 UTC on the 1st is already the 2nd in Ho Chi Minh City
EVENING = datetime(2026, 3, 1, 20, 0, tzinfo=UTC)
ZONE = "Asia/Ho_Chi_Minh"


def spend(s: Any, run_id: str, day: str, usd: float, project: str = "demo") -> None:
    from factory.store.cost import CostRepo

    CostRepo(s.store.db).record(
        RunCost(run_id, project, "FEAT-001", "FEAT-001", "dev", "m", day, day, usd, usd, usd)
    )


def test_today_in_the_cost_zone_with_grants(tmp_path: Path) -> None:
    cost = {"tz": ZONE, "budget": {"global_day_usd": 10}}
    _, s, _ = build(tmp_path, cost=cost, start=EVENING)
    spend(s, "R1", "2026-03-02", 1.5)
    spend(s, "R2", "2026-03-02", 2.0, project="other")
    spend(s, "R3", "2026-03-01", 7.0)
    for day, usd in (("2026-03-02", 3.0), ("2026-03-01", 100.0)):
        s.store.human.grant("global_day", "*", day, usd, request_id=None, now=EVENING)
    got = s.hooks.day_spend()
    assert got is not None
    assert (got.day, got.spent_usd, got.limit_usd) == ("2026-03-02", 3.5, 13.0)


def test_limit_off_still_reports_spending(tmp_path: Path) -> None:
    _, s, _ = build(tmp_path, cost={"tz": ZONE, "budget": {"global_day_usd": None}}, start=EVENING)
    spend(s, "R1", "2026-03-02", 1.5)
    got = s.hooks.day_spend()
    assert got is not None
    assert (got.spent_usd, got.limit_usd) == (1.5, None)
