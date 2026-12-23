"""Stage pipeline: verify_failed loop (acc. 3), RunDenied (acc. 4), handoff retry (acc. 8), misc."""

from __future__ import annotations

from typing import Any

import pytest

from factory import events as ev
from factory.hooks import RunDenied, StageCtx
from factory.memqueue import MemoryQueue
from factory.models import AgentResult, Finding, GateOutcome, Handoff, RunPlan
from factory.orchestrator import Orchestrator
from factory.ports import CONTINUE, Kill, StreamAction
from factory.runners.fake import FakeRunner, FakeTurn
from factory.worker import work
from tests.helpers import ho, stage_job

T1 = "T-012-01"
VERIFY = {"cmd": "go test ./...", "result": "pass"}
READY = ho(T1, "dev", "gate_code", "ready_for_review", verify=VERIFY)


def _runner(orch: Orchestrator) -> FakeRunner:
    assert isinstance(orch.s.runner, FakeRunner)
    return orch.s.runner


def _kinds(orch: Orchestrator) -> list[str]:
    return [e.kind for e in orch.s.store.events.list()]


def failing_build(ctx: StageCtx, result: AgentResult, h: Handoff | None) -> GateOutcome | None:
    if ctx.plan.role != "dev":
        return None
    return GateOutcome(
        passed=False,
        summary="go build failed",
        findings=[
            Finding(id="V-build", sev="major", ref="go build", msg="undefined: Handle", source="verify")
        ],
    )


def test_verify_failure_loops_back_to_dev_then_escalates(orch: Orchestrator) -> None:
    orch.s.hooks.add_after_agent(failing_build)
    _runner(orch).add("dev", READY, READY, READY, subject=T1)
    orch.s.queue.enqueue(stage_job(T1, "dev"))

    results = []
    for _ in range(3):
        assert work(orch, once=True) == 1
    results = [e.data for e in orch.s.store.events.list(kind=ev.ROUTE_DECIDED)]
    assert [r["next_role"] for r in results] == ["dev", "dev", "human"]
    assert work(orch, once=True) == 0  # nothing enqueued after escalation
    assert all(c.role == "dev" for c in _runner(orch).calls)  # gate_code never ran

    project = orch.cfg.project("demo")
    hs = orch.s.store.context.handoffs("demo", T1)
    assert [(h.from_role, h.to_role, h.status) for h in hs] == [("system", "dev", "verify_failed")] * 3
    [f] = orch.s.context.findings(project, project.repo_path, T1)
    assert (f.id, f.source, f.state, f.rounds) == ("T-012-01.V-build", "verify", "open", 2)
    assert _kinds(orch).count(ev.ESCALATED) == 1


def test_verify_pass_after_failure_closes_finding_and_reaches_gate(orch: Orchestrator) -> None:
    calls = {"n": 0}

    def fail_once(ctx: StageCtx, result: AgentResult, h: Handoff | None) -> GateOutcome | None:
        calls["n"] += 1
        return failing_build(ctx, result, h) if calls["n"] == 1 else GateOutcome(passed=True)

    orch.s.hooks.add_after_agent(fail_once)
    _runner(orch).add("dev", READY, READY, subject=T1)
    first = orch.run_stage(stage_job(T1, "dev"))
    assert first.status == "verify_failed" and first.next_role == "dev"
    second = orch.run_stage(stage_job(T1, "dev"))
    assert second.status == "routed" and second.next_role == "gate_code"
    project = orch.cfg.project("demo")
    [f] = orch.s.context.findings(project, project.repo_path, T1)
    assert f.state == "closed"


def test_run_denied_stops_before_runner(orch: Orchestrator) -> None:
    def deny(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        raise RunDenied("daily budget exhausted")

    orch.s.hooks.add_plan_run(deny)
    res = orch.run_stage(stage_job(T1, "dev"))
    assert res.status == "denied" and res.next_role == "human" and res.handoff_id is None
    assert _runner(orch).calls == []
    kinds = _kinds(orch)
    assert ev.RUN_DENIED in kinds and ev.ESCALATED in kinds and ev.RUN_STARTED not in kinds
    assert orch.s.store.events.list(kind=ev.RUN_DENIED)[0].data["reason"] == "daily budget exhausted"


def test_plan_run_hook_crash_fails_closed(orch: Orchestrator) -> None:
    def boom(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        raise KeyError("x")

    orch.s.hooks.add_plan_run(boom)
    assert orch.run_stage(stage_job(T1, "dev")).status == "denied"
    assert _runner(orch).calls == []


def test_plan_run_can_change_model(orch: Orchestrator) -> None:
    orch.s.hooks.add_plan_run(lambda plan, ctx: plan.model_copy(update={"model": "haiku"}))
    _runner(orch).add("dev", READY, subject=T1)
    orch.run_stage(stage_job(T1, "dev"))
    assert _runner(orch).calls[0].model == "haiku"


def test_missing_handoff_retries_once_then_succeeds(orch: Orchestrator) -> None:
    _runner(orch).add("dev", "I changed the code.", READY, subject=T1)
    res = orch.run_stage(stage_job(T1, "dev"))
    assert res.next_role == "gate_code"
    first, retry = _runner(orch).calls
    assert "Fix your handoff" not in first.prompt
    assert "Fix your handoff" in retry.prompt and "no ```handoff block" in retry.prompt
    assert retry.max_turns <= 5
    assert [r["attempt"] for r in orch.s.store.runs.list()] == [1, 2]
    assert ev.RUN_RETRY in _kinds(orch)


def test_invalid_handoff_twice_goes_to_human(orch: Orchestrator) -> None:
    bad = ho(T1, "dev", "qa", "ready_for_review", verify=VERIFY)  # wrong `to`
    _runner(orch).add("dev", bad, bad, subject=T1)
    res = orch.run_stage(stage_job(T1, "dev"))
    assert res.status == "escalated" and res.next_role == "human"
    assert len(_runner(orch).calls) == 2
    assert "to must be gate_code" in _runner(orch).calls[1].prompt
    assert isinstance(orch.s.queue, MemoryQueue) and orch.s.queue.jobs() == []


def test_killed_run_does_not_retry(orch: Orchestrator) -> None:
    def kill_all(plan: RunPlan, e: dict[str, Any]) -> StreamAction:
        return Kill("loop detected") if e.get("type") == "assistant" else CONTINUE

    orch.s.hooks.add_on_stream(kill_all)
    _runner(orch).add("dev", FakeTurn(text=READY, events=[{"type": "assistant"}]), subject=T1)
    res = orch.run_stage(stage_job(T1, "dev"))
    assert res.next_role == "human" and len(_runner(orch).calls) == 1
    assert orch.s.store.events.list(kind=ev.RUN_KILLED)[0].data["reason"] == "loop detected"
    assert orch.s.store.runs.list()[0]["status"] == "killed"


def test_pack_overflow_escalates(tmp_path: Any) -> None:
    from tests.fakes import make_config, make_services

    cfg = make_config(tmp_path, context={"kind": "null", "pack_budget_tokens": 1})
    s = make_services(tmp_path, cfg)
    o = Orchestrator(cfg, s)
    _runner(o).add("dev", READY, subject=T1)
    o.run_stage(stage_job(T1, "dev"))  # first handoff now exists → pack > 1 token
    res = o.run_stage(stage_job(T1, "dev"))
    assert res.status == "escalated" and len(_runner(o).calls) == 1


def test_gate_changes_requested_round_trip_escalates_on_third_round(orch: Orchestrator) -> None:
    finding = [{"id": "F1", "sev": "major", "msg": "missing test"}]
    r = _runner(orch)
    r.add("gate_code", ho(T1, "gate_code", "dev", "changes_requested", findings=finding), subject=T1)
    for _ in range(2):
        r.add(
            "dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=VERIFY, resolves=["F1"]), subject=T1
        )
        r.add("gate_code", ho(T1, "gate_code", "dev", "changes_requested"), subject=T1)
    assert orch.run_stage(stage_job(T1, "gate_code")).next_role == "dev"
    assert orch.run_stage(stage_job(T1, "dev")).next_role == "gate_code"
    assert orch.run_stage(stage_job(T1, "gate_code")).next_role == "dev"  # rounds 1
    assert orch.run_stage(stage_job(T1, "dev")).next_role == "gate_code"
    assert orch.run_stage(stage_job(T1, "gate_code")).next_role == "human"  # rounds 2


def test_after_agent_hook_crash_is_a_failed_gate(orch: Orchestrator) -> None:
    def crash(ctx: StageCtx, result: AgentResult, h: Handoff | None) -> GateOutcome | None:
        raise RuntimeError("profile missing")

    orch.s.hooks.add_after_agent(crash)
    _runner(orch).add("dev", READY, subject=T1)
    res = orch.run_stage(stage_job(T1, "dev"))
    assert res.status == "verify_failed"


def test_non_stage_job_rejected(orch: Orchestrator) -> None:
    with pytest.raises(ValueError):
        orch.run_stage(stage_job(T1, "dev").model_copy(update={"kind": "other"}))
