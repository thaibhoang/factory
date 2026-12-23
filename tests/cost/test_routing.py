from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from factory.cost.config import CostConfig, RouteRule
from factory.cost.routing_policy import RouteInput, route
from factory.hooks import StageCtx
from factory.models import Event, Finding, RunPlan
from factory.services import Services
from tests.cost.helpers import build, kinds, turn
from tests.helpers import stage_job

DEFAULT = CostConfig().routing
ROLE_DEFAULT = {
    "ba": "opus",
    "pm": "sonnet",
    "dev": "sonnet",
    "qa": "sonnet",
    "gate_code": "sonnet",
    "gate_spec": "sonnet",
    "gate_plan": "sonnet",
}


@pytest.mark.parametrize(
    ("x", "expected"),
    [
        (RouteInput("dev"), ("sonnet", "medium")),
        (RouteInput("dev", verify_fails=1), ("sonnet", "medium")),
        (RouteInput("dev", verify_fails=2), ("opus", "high")),
        (RouteInput("dev", verify_fails=5, finding_rounds=[3]), ("opus", "high")),
        (RouteInput("gate_code"), ("sonnet", "medium")),
        (RouteInput("gate_code", finding_rounds=[0, 0]), ("sonnet", "medium")),
        (RouteInput("gate_code", finding_rounds=[0, 1]), ("opus", "medium")),
        (RouteInput("gate_spec", finding_rounds=[2]), ("opus", "medium")),
        (RouteInput("gate_plan", finding_rounds=[1]), ("opus", "medium")),
        (RouteInput("qa", finding_rounds=[4]), ("sonnet", "medium")),  # qa is not a gate_* role
        (RouteInput("qa", labels={"trivial": True}), ("haiku", "medium")),
        (RouteInput("qa", labels={"trivial": "false"}), ("sonnet", "medium")),
        (RouteInput("dev", labels={"trivial": True}), ("sonnet", "medium")),
        (RouteInput("ba", verify_fails=3), ("opus", "medium")),
    ],
)
def test_default_rules_table(x: RouteInput, expected: tuple[str, str]) -> None:
    c = route(DEFAULT, x, ROLE_DEFAULT[x.role], "medium")
    assert (c.model, c.effort) == expected


def _rules(*raw: dict[str, object]) -> list[RouteRule]:
    return CostConfig.model_validate({"routing": list(raw)}).routing


def test_later_matching_rule_wins_per_field() -> None:
    rules = _rules(
        {"when": {"role": "dev"}, "set": {"model": "opus", "effort": "high"}},
        {"when": {"attempt_gte": 2}, "set": {"model": "haiku"}},
    )
    c = route(rules, RouteInput("dev"), "sonnet", "low")
    assert (c.model, c.effort) == ("opus", "high")
    c = route(rules, RouteInput("dev", attempt=2), "sonnet", "low")
    assert (c.model, c.effort, c.rules) == ("haiku", "high", (0, 1))
    assert route(rules, RouteInput("qa", attempt=1), "sonnet", "low").rules == ()


def test_prev_status_condition_and_config_override() -> None:
    rules = _rules({"when": {"prev_status": ["killed", "timeout"]}, "set": {"effort": "low"}})
    assert route(rules, RouteInput("dev", prev_status="killed"), "sonnet", "high").effort == "low"
    assert route(rules, RouteInput("dev", prev_status="ok"), "sonnet", "high").effort == "high"
    # user rules replace the defaults; an empty list disables routing
    assert route(rules, RouteInput("dev", verify_fails=9), "sonnet", "high").model == "sonnet"
    assert CostConfig.model_validate({"routing": []}).routing == []


def _verify_failed(s: Services, subject: str, n: int) -> None:
    for i in range(n):
        s.events.emit(
            Event(
                id=f"E-vf{i}",
                ts=datetime(2026, 1, 1, tzinfo=UTC),
                kind="handoff.accepted",
                project="demo",
                subject=subject,
                role="dev",
                data={"status": "verify_failed"},
            )
        )


def test_plan_run_routes_dev_after_two_verify_failures(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    runner.add("dev", turn("T-001-01", "dev", "gate_code", "ready_for_review"))
    _verify_failed(s, "T-001-01", 2)
    orch.run_stage(stage_job("T-001-01", "dev"))
    assert (runner.calls[0].model, runner.calls[0].effort) == ("opus", "high")
    (routed,) = kinds(s, "cost.routed")
    assert routed["from_model"] == "sonnet" and routed["rules"] == [1]


def test_explicit_job_model_wins_over_routing(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    runner.add("dev", turn("T-001-01", "dev", "gate_code", "ready_for_review"))
    _verify_failed(s, "T-001-01", 2)
    orch.run_stage(stage_job("T-001-01", "dev", model="haiku"))
    assert (runner.calls[0].model, runner.calls[0].effort) == ("haiku", "high")


def test_gate_escalates_on_open_finding_rounds_and_qa_trivial_label(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    put = s.store.context.put_finding
    put(
        "demo",
        Finding(id="T-001-01.F1", subject="T-001-01", sev="major", msg="x", rounds=1, state="closed"),
        claim=None,
        now=now,
    )
    runner.add("gate_code", turn("T-001-01", "gate_code", "qa", "approved"))
    orch.run_stage(stage_job("T-001-01", "gate_code"))
    assert runner.calls[-1].model == "sonnet"  # closed findings do not count
    put(
        "demo",
        Finding(id="T-001-01.F2", subject="T-001-01", sev="major", msg="y", rounds=1),
        claim=None,
        now=now,
    )
    runner.add("gate_code", turn("T-001-01", "gate_code", "qa", "approved"))
    orch.run_stage(stage_job("T-001-01", "gate_code"))
    assert runner.calls[-1].model == "opus"


def test_qa_trivial_label_is_read_from_the_plan(tmp_path: Path) -> None:
    orch, s, _ = build(tmp_path)
    job = stage_job("T-001-02", "qa")
    project = orch.cfg.project("demo")

    def plan_for(labels: dict[str, str]) -> RunPlan:
        plan = RunPlan(
            run_id="R-q",
            project=project,
            role="qa",
            subject="T-001-02",
            worktree=project.repo_path,
            model="sonnet",
            effort="low",
            max_turns=40,
            timeout_s=60,
            labels=labels,
        )
        ctx = StageCtx(job=job, project=project, plan=plan, worktree=plan.worktree, services=s, cfg=orch.cfg)
        return s.hooks.run_plan_run(plan, ctx)

    assert plan_for({"job_id": job.id, "trivial": "true"}).model == "haiku"
    assert plan_for({"job_id": job.id, "trivial": "false"}).model == "sonnet"
    assert plan_for({"job_id": job.id}).model == "sonnet"
