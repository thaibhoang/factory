from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.cost.config import CostConfig
from factory.models import feature_of
from factory.services import Services
from factory.store.cost import CostRepo, RunCost
from tests.cost.helpers import build, kinds, turn
from tests.helpers import stage_job

READY = ("gate_code", "ready_for_review")


def spend(s: Services, run_id: str, subject: str, usd: float, project: str = "demo") -> None:
    day = "2026-01-01"
    CostRepo(s.store.db).record(
        RunCost(run_id, project, subject, feature_of(subject), "dev", "sonnet", day, day, usd, None, usd)
    )


def test_per_run_and_tightest_remaining_cap(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path, cost={"budget": {"per_run_usd": 0.5, "per_feature_usd": 2.0}})
    runner.add("dev", turn("T-001-01", "dev", *READY), turn("T-001-02", "dev", *READY))
    orch.run_stage(stage_job("T-001-01", "dev"))
    assert runner.calls[0].max_cost_usd == 0.5
    spend(s, "R-old", "T-001-09", 1.8)
    orch.run_stage(stage_job("T-001-02", "dev"))
    assert runner.calls[1].max_cost_usd == pytest.approx(0.2)


@pytest.mark.parametrize(
    ("level", "seed", "denied", "allowed"),
    [
        ("task", [("T-001-01", 1.0, "demo")], "T-001-01", "T-001-02"),
        ("feature", [("T-001-01", 0.5, "demo"), ("T-001-02", 0.5, "demo")], "FEAT-001", "FEAT-002"),
        ("project_day", [("T-002-01", 1.0, "demo"), ("T-001-01", 9.0, "other")], "T-001-01", None),
        ("global_day", [("T-002-01", 1.0, "other")], "T-001-01", None),
    ],
)
def test_spent_level_denies_and_escalates(
    tmp_path: Path, level: str, seed: list[tuple[str, float, str]], denied: str, allowed: str | None
) -> None:
    limit = {"global_day": "global_day_usd"}.get(level, f"per_{level}_usd")
    orch, s, runner = build(tmp_path, cost={"budget": {limit: 1.0}})
    for i, (subject, usd, project) in enumerate(seed):
        spend(s, f"R-{i}", subject, usd, project)
    res = orch.run_stage(stage_job(denied, "pm" if denied.startswith("FEAT") else "dev"))
    assert res.status == "denied" and res.next_role == "human" and runner.calls == []
    (exceeded,) = kinds(s, "budget.exceeded")
    assert (exceeded["level"], exceeded["spent"], exceeded["limit"]) == (level, 1.0, 1.0)
    assert [e["cause"] for e in kinds(s, "escalated")] == ["denied"]
    if allowed:  # another task / feature is not affected by this level
        role, to, status = ("pm", "tech", "ready_for_plan") if allowed.startswith("FEAT") else ("dev", *READY)
        runner.add(role, turn(allowed, role, to, status))
        assert orch.run_stage(stage_job(allowed, role)).status == "routed"


def test_warning_at_80_percent(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path, cost={"budget": {"per_task_usd": 1.0}})
    runner.add("dev", turn("T-001-01", "dev", *READY), turn("T-001-02", "dev", *READY))
    spend(s, "R-a", "T-001-01", 0.8)
    spend(s, "R-b", "T-001-02", 0.79)
    orch.run_stage(stage_job("T-001-01", "dev"))
    assert kinds(s, "budget.warning") == [
        {"level": "task", "key": "demo/T-001-01", "day": "2026-01-01", "spent": 0.8, "limit": 1.0}
    ]
    assert runner.calls[0].max_cost_usd == pytest.approx(0.2)
    orch.run_stage(stage_job("T-001-02", "dev"))
    assert len(kinds(s, "budget.warning")) == 1


@pytest.mark.parametrize(
    ("tz", "start", "same_day_s", "next_day_s"),
    [
        # UTC: spend at 23:00Z; 23:30Z is the same day, 00:00:01Z the next
        ("UTC", datetime(2026, 1, 1, 23, 0, tzinfo=UTC), 1800, 3601),
        # New York (UTC-5): spend at 03:00Z = 22:00 local; 04:30Z is still Jan 1 there, 05:00:01Z is Jan 2
        ("America/New_York", datetime(2026, 1, 2, 3, 0, tzinfo=UTC), 5400, 7201),
    ],
)
def test_daily_budget_resets_at_local_midnight(
    tmp_path: Path, tz: str, start: datetime, same_day_s: int, next_day_s: int
) -> None:
    orch, s, runner = build(tmp_path, cost={"tz": tz, "budget": {"global_day_usd": 1.0}}, start=start)
    runner.add("dev", turn("T-001-01", "dev", *READY, usd=1.0), turn("T-001-03", "dev", *READY))
    assert orch.run_stage(stage_job("T-001-01", "dev")).status == "routed"
    clock = s.clock
    clock.advance(same_day_s)  # type: ignore[attr-defined]
    assert orch.run_stage(stage_job("T-001-02", "dev")).status == "denied"
    clock.advance(next_day_s - same_day_s)  # type: ignore[attr-defined]
    assert orch.run_stage(stage_job("T-001-03", "dev")).status == "routed"


def test_feature_budget_backstops_endless_follow_up_tasks(tmp_path: Path) -> None:
    """Core review F5.1: a pm that opens a follow-up task at every join never trips the no-progress cap;
    the per-feature budget stops the feature once its tasks have spent it."""
    orch, s, runner = build(tmp_path, cost={"budget": {"per_feature_usd": 1.0}})
    for i in (1, 2, 3):
        runner.add("dev", turn(f"T-001-0{i}", "dev", *READY, usd=0.4))
    assert orch.run_stage(stage_job("T-001-01", "dev")).status == "routed"
    assert orch.run_stage(stage_job("T-001-02", "dev")).status == "routed"
    assert orch.run_stage(stage_job("T-001-03", "dev")).status == "routed"  # 0.8 spent: still allowed
    res = orch.run_stage(stage_job("FEAT-001", "pm"))  # the join that would open T-001-04
    assert res.status == "denied" and res.next_role == "human"
    assert kinds(s, "budget.exceeded")[-1]["level"] == "feature"
    assert kinds(s, "escalated")[-1]["cause"] == "denied"
    assert orch.run_stage(stage_job("T-001-04", "dev")).status == "denied"  # the follow-up is stopped too


def test_turn_cap_per_role(tmp_path: Path) -> None:
    orch, _, runner = build(tmp_path, cost={"max_turns": {"dev": 10}})
    runner.add("dev", turn("T-001-01", "dev", *READY), turn("T-001-02", "dev", *READY))
    orch.run_stage(stage_job("T-001-01", "dev", max_turns=100))
    assert runner.calls[0].max_turns == 10
    (tmp_path / "b").mkdir()
    orch2, _, runner2 = build(tmp_path / "b")
    runner2.add("dev", turn("T-001-02", "dev", *READY))
    orch2.run_stage(stage_job("T-001-02", "dev", max_turns=100))
    assert runner2.calls[0].max_turns == 60  # roles.dev.max_turns


def test_warning_once_per_level_key_and_day(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path, cost={"budget": {"per_feature_usd": 1.0}})
    spend(s, "R-a", "T-001-01", 0.85)
    for i in (2, 3):
        runner.add("dev", turn(f"T-001-0{i}", "dev", *READY))
        orch.run_stage(stage_job(f"T-001-0{i}", "dev"))
    assert [w["key"] for w in kinds(s, "budget.warning")] == ["demo/FEAT-001"]
    s.clock.advance(86400)  # type: ignore[attr-defined]
    runner.add("dev", turn("T-001-04", "dev", *READY))
    orch.run_stage(stage_job("T-001-04", "dev"))
    assert [w["day"] for w in kinds(s, "budget.warning")] == ["2026-01-01", "2026-01-02"]


def test_remaining_below_min_run_is_denied(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path, cost={"budget": {"per_task_usd": 1.0, "min_run_usd": 0.05}})
    spend(s, "R-a", "T-001-01", 0.96)
    assert orch.run_stage(stage_job("T-001-01", "dev")).status == "denied" and runner.calls == []


def test_budgets_are_on_by_default_and_null_disables(tmp_path: Path) -> None:
    b = CostConfig().budget
    assert None not in (b.per_run_usd, b.per_feature_usd, b.per_project_day_usd, b.global_day_usd)
    off = CostConfig.model_validate({"budget": {"per_feature_usd": None, "per_run_usd": 2}}).budget
    assert off.per_feature_usd is None and off.per_run_usd == 2 and off.global_day_usd == b.global_day_usd
    orch, s, _ = build(tmp_path)  # no budget section at all
    spend(s, "R-a", "T-001-01", b.per_feature_usd or 0)
    res = orch.run_stage(stage_job("T-001-02", "dev"))
    assert res.status == "denied" and kinds(s, "budget.exceeded")[0]["level"] == "feature"
