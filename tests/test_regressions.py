"""Regression tests from the round-1 review (R1-R6) plus the related round-2 fixes."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from factory.hooks import StageCtx
from factory.models import AgentRequest, AgentResult, Finding, GateOutcome, Handoff, RunPlan
from factory.orchestrator import Orchestrator
from factory.ports import CONTINUE, Kill, StreamAction
from factory.runners.claude_code import ClaudeCodeRunner
from factory.runners.fake import FakeRunner
from tests.fakes import make_config, make_services
from tests.helpers import ho, stage_job

T1 = "T-012-01"
V = {"cmd": "go test ./...", "result": "pass"}


def _orch(tmp_path: Path, **user: Any) -> Orchestrator:
    cfg = make_config(tmp_path, **user)
    return Orchestrator(cfg, make_services(tmp_path, cfg))


def _r(o: Orchestrator) -> FakeRunner:
    assert isinstance(o.s.runner, FakeRunner)
    return o.s.runner


def test_R1_gate_relisting_finding_resets_rounds_no_escalation(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    f1 = [{"id": "F1", "sev": "major", "ref": "AC1", "msg": "nil deref on empty input"}]
    _r(o).add("gate_code", ho(T1, "gate_code", "dev", "changes_requested", findings=f1), subject=T1)
    for _ in range(4):
        _r(o).add("gate_code", ho(T1, "gate_code", "dev", "changes_requested", findings=f1), subject=T1)
        _r(o).add(
            "dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V, resolves=["F1"]), subject=T1
        )
    o.run_stage(stage_job(T1, "gate_code"))
    nexts = []
    for _ in range(4):
        o.run_stage(stage_job(T1, "dev"))
        nexts.append(o.run_stage(stage_job(T1, "gate_code")).next_role)
    p = o.cfg.project("demo")
    [f] = o.s.context.findings(p, p.repo_path, T1)
    # 4 rejections of the same major finding: expected escalation to human (rounds >= 2)
    assert "human" in nexts, (nexts, f.rounds, f.state)


def test_R1b_new_finding_reusing_id_overwrites_old(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    _r(o).add(
        "gate_code",
        ho(
            T1,
            "gate_code",
            "dev",
            "changes_requested",
            findings=[{"id": "F1", "sev": "major", "msg": "SQL injection in q"}],
        ),
        ho(
            T1,
            "gate_code",
            "dev",
            "changes_requested",
            findings=[{"id": "F1", "sev": "minor", "msg": "rename var"}],
        ),
        subject=T1,
    )
    _r(o).add(
        "dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1
    )  # did not fix/claim
    o.run_stage(stage_job(T1, "gate_code"))
    o.run_stage(stage_job(T1, "dev"))
    o.run_stage(stage_job(T1, "gate_code"))
    p = o.cfg.project("demo")
    msgs = [f.msg for f in o.s.context.findings(p, p.repo_path, T1)]
    assert "SQL injection in q" in msgs, msgs


def test_R2_qa_verify_finding_not_closed_after_qa_passes(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    n = {"c": 0}

    def hook(ctx: StageCtx, r: AgentResult, h: Handoff | None) -> GateOutcome | None:
        n["c"] += 1
        if n["c"] == 1:
            return GateOutcome(
                passed=False,
                summary="acceptance test red",
                findings=[Finding(id="V-test", sev="major", msg="TestOTP failed", source="verify")],
            )
        return GateOutcome(passed=True)

    o.s.hooks.add_after_agent(hook)
    _r(o).add("qa", ho(T1, "qa", "pm", "done"), ho(T1, "qa", "pm", "done"), subject=T1)
    assert o.run_stage(stage_job(T1, "qa")).status == "verify_failed"
    o.run_stage(stage_job(T1, "qa"))
    p = o.cfg.project("demo")
    [f] = o.s.context.findings(p, p.repo_path, T1)
    assert f.state == "closed", (f.state, f.rounds)  # ARCH §6: closes when the author's next handoff passes


def test_R3_fixup_run_skips_plan_run(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    seen: list[str] = []

    def cap(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        seen.append(plan.run_id)
        return plan.model_copy(update={"max_cost_usd": 0.5})

    o.s.hooks.add_plan_run(cap)
    _r(o).add("dev", "no handoff here", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    o.run_stage(stage_job(T1, "dev"))
    assert len(_r(o).calls) == 2
    assert len(seen) == 2, f"plan_run ran {len(seen)}x for 2 agent runs (budget never re-checked)"


class _H:
    """Streams `lines`, then idle events until terminated (like a process that keeps going)."""

    def __init__(self, lines: list[str]) -> None:
        self._l = lines
        self.stopped = False

    @property
    def stdout(self) -> Iterator[str]:
        yield from self._l
        while not self.stopped:
            time.sleep(0.005)
            yield json.dumps({"type": "user"}) + "\n"

    def terminate(self) -> None:
        self.stopped = True

    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int | None:
        return -15


class _S:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    def spawn(self, argv: Any, *, cwd: Any, env: Any, stdin_text: Any, stderr_path: Any) -> _H:
        return _H(self.lines)


def test_R4_killed_run_records_zero_usage(tmp_path: Path) -> None:
    usage = {"input_tokens": 50_000, "output_tokens": 4_000, "cache_read_input_tokens": 200_000}
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": f"m{i}",
                    "usage": usage,
                    "content": [{"type": "tool_use", "name": "Bash", "input": {}}],
                },
            }
        )
        + "\n"
        for i in range(10)
    ]
    n = {"c": 0}

    def on_stream(e: dict[str, Any]) -> StreamAction:
        n["c"] += 1
        return Kill("loop") if n["c"] >= 10 else CONTINUE

    req = AgentRequest(
        prompt="x",
        cwd=tmp_path,
        model="opus",
        max_turns=60,
        timeout_s=30,
        transcript_path=tmp_path / "t.jsonl",
    )
    r = ClaudeCodeRunner(spawner=_S(lines), kill_grace_s=0.01).run(req, on_stream)
    assert r.status == "killed"
    assert r.usage.input_tokens == 500_000 and r.usage.output_tokens == 40_000, r.usage
    assert r.usage.cache_read_tokens == 2_000_000 and r.usage.num_turns == 10 and r.usage_estimated


def test_R6_replan_after_blocked_task_runs_dev_on_feature(tmp_path: Path) -> None:
    F, T2 = "FEAT-012", "T-012-02"
    o = _orch(tmp_path)
    r = _r(o)
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    r.add(
        "gate_plan", ho(F, "gate_plan", "dev", "approved"), ho(F, "gate_plan", "dev", "approved"), subject=F
    )
    r.add("dev", ho(T1, "dev", "pm", "blocked", open=["which SMS provider?"]), subject=T1)
    r.add("dev", ho(T2, "dev", "gate_code", "ready_for_review", verify=V), subject=T2)
    r.add("pm", ho(F, "pm", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    o.run_stage(stage_job(F, "tech"))
    first = o.run_stage(stage_job(F, "gate_plan"))
    assert len(first.enqueued) == 2
    o.run_stage(stage_job(T1, "dev"))  # blocked -> pm (on the task)
    o.run_stage(stage_job(T2, "dev"))  # in review
    o.run_stage(stage_job(F, "pm"))  # pm answers, asks gate_plan again
    second = o.run_stage(stage_job(F, "gate_plan"))
    jobs = [j for j in o.s.queue.jobs() if j.id in second.enqueued]
    assert [j.subject for j in jobs] == [T1], [(j.subject, j.role) for j in jobs]


# -- round 2: seams and loop caps


def test_max_visits_caps_ping_pong_without_repeated_ids(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    r = _r(o)
    for i in range(6):  # gate invents a new finding id every round; dev never claims anything
        r.add(
            "gate_code",
            ho(T1, "gate_code", "dev", "changes_requested", findings=[{"sev": "major", "msg": f"issue {i}"}]),
            subject=T1,
        )
        r.add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    nexts = []
    for _ in range(6):
        nexts.append(o.run_stage(stage_job(T1, "gate_code")).next_role)
        if nexts[-1] == "human":
            break
        o.run_stage(stage_job(T1, "dev"))
    # dev's first ready_for_review is a milestone (resets once); later laps re-reach it, which is no progress
    assert nexts == ["dev", "dev", "dev", "dev", "dev", "human"]
    assert [c.role for c in r.calls].count("gate_code") == 5  # the 6th gate run never started
    reason = o.s.store.events.list(kind="escalated")[-1].data["reason"]
    assert "max_visits_without_progress 4" in reason


def test_handoff_accepted_event_carries_findings(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    f1 = [{"id": "F1", "sev": "major", "ref": "AC1", "at": "a.go:3", "msg": "nil deref"}]
    _r(o).add("gate_code", ho(T1, "gate_code", "dev", "changes_requested", findings=f1), subject=T1)
    o.run_stage(stage_job(T1, "gate_code"))
    [e] = o.s.store.events.list(kind="handoff.accepted")
    assert e.data["findings"] == [
        {
            "id": "T-012-01.F1",
            "sev": "major",
            "ref": "AC1",
            "at": "a.go:3",
            "msg": "nil deref",
            "source": "gate",
        }
    ]
    assert e.data["closed"] == [] and e.data["resolves"] == []


def test_failed_check_on_gate_run_escalates(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    o.s.hooks.add_after_agent(lambda c, r, h: GateOutcome(passed=False, summary="anticheat: tests deleted"))
    _r(o).add("gate_code", ho(T1, "gate_code", "qa", "approved"), subject=T1)
    res = o.run_stage(stage_job(T1, "gate_code"))
    assert res.status == "escalated" and res.next_role == "human"
    assert o.s.store.events.list(kind="after_agent.failed")[0].data["summaries"] == [
        "anticheat: tests deleted"
    ]


def test_blocked_dev_handoff_survives_failed_checks(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    o.s.hooks.add_after_agent(lambda c, r, h: GateOutcome(passed=False, summary="build red"))
    _r(o).add("dev", ho(T1, "dev", "pm", "blocked", open=["which SMS provider?"]), subject=T1)
    res = o.run_stage(stage_job(T1, "dev"))
    assert res.next_role == "pm" and res.status == "routed"


def test_api_error_run_is_not_retried(tmp_path: Path) -> None:
    from factory.runners.fake import FakeTurn

    o = _orch(tmp_path)
    _r(o).add("dev", FakeTurn(text="Authentication error", status="error"), subject=T1)
    res = o.run_stage(stage_job(T1, "dev"))
    assert res.next_role == "human" and len(_r(o).calls) == 1


def test_plan_run_worktree_is_used_everywhere(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    task_wt = tmp_path / "wt" / T1
    task_wt.mkdir(parents=True)
    seen: list[Path] = []
    o.s.hooks.add_plan_run(lambda p, c: p.model_copy(update={"worktree": task_wt}))
    o.s.hooks.add_after_agent(lambda c, r, h: seen.append(c.worktree) or GateOutcome(passed=True))
    _r(o).add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    res = o.run_stage(stage_job(T1, "dev"))
    assert _r(o).calls[0].cwd == task_wt and seen == [task_wt]
    [job] = [j for j in o.s.queue.jobs() if j.id in res.enqueued]  # type: ignore[attr-defined]
    assert job.payload["worktree"] == str(task_wt)


def test_pack_tools_and_notes_reach_the_request(tmp_path: Path) -> None:
    from factory.models import Pack

    class Ctx:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

        def pack(self, *a: Any) -> Pack:
            return Pack(
                text="ctx pack",
                push=False,
                notes="## Factory checks failed\n- V-build",
                allowed_tools=("mcp__ctxkit",),
            )

    cfg = make_config(tmp_path)
    base = make_services(tmp_path, cfg)
    o = Orchestrator(cfg, make_services(tmp_path, cfg, context=Ctx(base.context), store=base.store))
    _r(o).add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    o.run_stage(stage_job(T1, "dev"))
    req = _r(o).calls[0]
    assert req.allowed_tools[-1] == "mcp__ctxkit" and "Read" in req.allowed_tools
    assert "V-build" in req.prompt and "ctx pack" not in req.prompt


def test_worker_provider_from_config(tmp_path: Path) -> None:
    from factory.worker import SimpleWorker

    assert isinstance(make_services(tmp_path).worker, SimpleWorker)
    import pytest

    with pytest.raises(ValueError, match="no worker provider named 'durable'"):
        make_services(tmp_path, make_config(tmp_path, worker={"kind": "durable"}))


def test_config_null_kind_and_relative_repo(tmp_path: Path) -> None:
    from factory.config import config_from_dict

    cfg = config_from_dict(
        {"state_dir": "s", "context": {"kind": None}, "projects": {"d": {"repo_path": "repos/d"}}},
        base_dir=tmp_path,
    )
    assert cfg.context.kind == "null" and cfg.projects["d"].repo_path == (tmp_path / "repos/d").resolve()


def test_model_from_init_event(tmp_path: Path) -> None:
    lines = [
        json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5-5"}) + "\n",
        json.dumps({"type": "result", "subtype": "success", "result": "ok", "total_cost_usd": 0.1}) + "\n",
    ]

    class Once(_H):
        @property
        def stdout(self) -> Iterator[str]:
            yield from self._l

        def wait(self, timeout: float | None = None) -> int | None:
            return 0

    class S(_S):
        def spawn(self, argv: Any, *, cwd: Any, env: Any, stdin_text: Any, stderr_path: Any) -> _H:
            return Once(self.lines)

    req = AgentRequest(
        prompt="x",
        cwd=tmp_path,
        model="opus",
        max_turns=5,
        timeout_s=10,
        transcript_path=tmp_path / "t.jsonl",
    )
    r = ClaudeCodeRunner(spawner=S(lines)).run(req)
    assert r.model == "claude-opus-5-5" and not r.usage_estimated and r.usage.cost_usd == 0.1


# -- round 3 (reviewer repros R7-R10)


def test_R7_qa_fail_loop_never_escalates(tmp_path: Path) -> None:
    """dev -> gate_code approved -> qa qa_failed (same major F1) forever. gate_code's approval resets the
    max_rounds counter AND closes qa's F1, so qa's re-listed F1 becomes a fresh F<n> with rounds 0."""
    o = _orch(tmp_path)
    r = _r(o)
    qf = [{"id": "F1", "sev": "major", "ref": "AC1", "msg": "OTP is not re-sent on retry"}]
    for _ in range(6):
        r.add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
        r.add("gate_code", ho(T1, "gate_code", "qa", "approved"), subject=T1)
        r.add("qa", ho(T1, "qa", "dev", "qa_failed", findings=qf), subject=T1)
    nexts = []
    for _ in range(6):
        o.run_stage(stage_job(T1, "dev"))
        o.run_stage(stage_job(T1, "gate_code"))
        nexts.append(o.run_stage(stage_job(T1, "qa")).next_role)
        if nexts[-1] == "human":
            break
    p = o.cfg.project("demo")
    fs = [(f.id, f.state, f.rounds) for f in o.s.context.findings(p, p.repo_path, T1)]
    assert "human" in nexts, (nexts, fs)


def test_R8_blocked_pm_loop_never_escalates(tmp_path: Path) -> None:
    """dev blocked -> pm ready_for_dev -> dev blocked ... is not a 'bounce', so nothing caps it."""
    o = _orch(tmp_path)
    r = _r(o)
    for _ in range(6):
        r.add("dev", ho(T1, "dev", "pm", "blocked"), subject=T1)
        r.add("pm", ho(T1, "pm", "dev", "ready_for_dev"), subject=T1)
    nexts = []
    for _ in range(6):
        nexts.append(o.run_stage(stage_job(T1, "dev")).next_role)
        if nexts[-1] == "human":
            break
        nexts.append(o.run_stage(stage_job(T1, "pm")).next_role)
        if nexts[-1] == "human":
            break
    assert "human" in nexts, nexts


def test_R8b_kept_help_handoff_closes_still_failing_verify_findings(tmp_path: Path) -> None:
    """Verify fails twice on the same stable id; on the 2nd run dev says blocked, so its handoff is kept.
    submit -> _apply -> close_deterministic closes T.V-build although the check just failed again."""
    o = _orch(tmp_path)
    bad = GateOutcome(
        passed=False, summary="build red", findings=[Finding(id="V-build", sev="major", msg="undefined: H")]
    )
    o.s.hooks.add_after_agent(lambda c, r, h: bad)
    r = _r(o)
    r.add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    r.add("dev", ho(T1, "dev", "pm", "blocked"), subject=T1)
    assert o.run_stage(stage_job(T1, "dev")).status == "verify_failed"
    o.run_stage(stage_job(T1, "dev"))
    p = o.cfg.project("demo")
    [f] = o.s.context.findings(p, p.repo_path, T1)
    assert f.state != "closed", (f.id, f.state, f.rounds)


def test_R10_event_finding_ids_match_store(tmp_path: Path) -> None:
    """handoff.accepted carries the agent's ids, not the ids the context assigned (id-less -> '',
    reused closed id -> renumbered). trace/learning cannot join `closed`/`resolves` to opened findings."""
    o = _orch(tmp_path)
    r = _r(o)
    r.add(
        "gate_code",
        ho(T1, "gate_code", "dev", "changes_requested", findings=[{"sev": "major", "msg": "nil deref"}]),
        subject=T1,
    )
    o.run_stage(stage_job(T1, "gate_code"))
    [e] = o.s.store.events.list(kind="handoff.accepted")
    p = o.cfg.project("demo")
    store_ids = [f.id for f in o.s.context.findings(p, p.repo_path, T1)]
    assert [f["id"] for f in e.data["findings"]] == store_ids  # [''] != ['T-012-01.F1']


def test_join_key_changes_with_a_new_task_wave(tmp_path: Path) -> None:
    F, T2 = "FEAT-012", "T-012-02"
    o = _orch(tmp_path)
    r = _r(o)
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1]), subject=F)
    r.add("pm", ho(F, "pm", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    for t in (T1, T2):
        r.add("qa", ho(t, "qa", "pm", "done", verify=V), subject=t)
    o.run_stage(stage_job(F, "tech"))
    first = o.run_stage(stage_job(T1, "qa"))
    o.run_stage(stage_job(F, "pm"))  # second wave adds T2
    second = o.run_stage(stage_job(T2, "qa"))
    keys = {j.idempotency_key for j in o.s.queue.jobs() if j.id in first.enqueued + second.enqueued}  # type: ignore[attr-defined]
    assert len(first.enqueued) == 1 and len(second.enqueued) == 1 and len(keys) == 2


def test_join_of_the_same_feature_id_in_two_projects(tmp_path: Path) -> None:
    F = "FEAT-012"
    projects = {}
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        projects[name] = {"repo_path": str(tmp_path / name), "stack": "go", "approve_spec": False}
    o = _orch(tmp_path, projects=projects)
    r = _r(o)
    joins = []
    for name in projects:
        r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1]), subject=F)
        r.add("qa", ho(T1, "qa", "pm", "done", verify=V), subject=T1)
        o.run_stage(stage_job(F, "tech").model_copy(update={"project": name, "id": f"J-tech-{name}"}))
        out = o.run_stage(stage_job(T1, "qa").model_copy(update={"project": name, "id": f"J-qa-{name}"}))
        joins += out.enqueued
    queued = {j.id: j.project for j in o.s.queue.jobs()}  # type: ignore[attr-defined]
    assert [queued[j] for j in joins] == ["one", "two"]


# -- round 4 (reviewer repros R11-R12)

F = "FEAT-012"


def test_R11_pm_run_closes_devs_failing_verify_findings(tmp_path: Path) -> None:
    """verify.md: after_agent runs for dev and qa only (returns None for pm). dev's build is red and dev says
    blocked -> pm on the task. pm 'passed every check' (no outcome at all), so checks_passed closes V-build:
    the next dev pack has no 'Factory checks failed' note and the finding's rounds restart from 0."""
    o = _orch(tmp_path)
    bad = GateOutcome(
        passed=False, summary="build red", findings=[Finding(id="V-build", sev="major", msg="undefined: H")]
    )
    o.s.hooks.add_after_agent(lambda c, r, h: bad if c.plan.role in ("dev", "qa") else None)
    r = _r(o)
    r.add("dev", ho(T1, "dev", "pm", "blocked", open=["which SMS provider?"]), subject=T1)
    r.add("pm", ho(T1, "pm", "dev", "ready_for_dev"), subject=T1)
    o.run_stage(stage_job(T1, "dev"))  # red build + blocked -> pm (synthetic recorded first)
    o.run_stage(stage_job(T1, "pm"))  # pm answers; no verify outcome for pm
    p = o.cfg.project("demo")
    fs = [(f.id, f.state) for f in o.s.context.findings(p, p.repo_path, T1)]
    assert fs == [(f"{T1}.V-build", "open")], fs
    assert "V-build" in o.s.context.pack(p, p.repo_path, "dev", T1, {}).notes


def test_R12_healthy_feature_hits_max_visits_at_the_join(tmp_path: Path) -> None:
    """Flow per the prompts: gate_spec approved -> pm -> tech plan_ready -> pm needs_review -> gate_plan
    changes_requested (x2, back to pm) -> approved -> dev -> gate_code -> qa done -> join pm.
    pm is a hub role: its 5th stage on the feature is the join; it must not count as a loop."""
    o = _orch(tmp_path)
    r = _r(o)
    r.add("gate_spec", ho(F, "gate_spec", "pm", "approved"), subject=F)
    r.add("pm", ho(F, "pm", "tech", "ready_for_plan"), subject=F)
    r.add("tech", ho(F, "tech", "pm", "plan_ready"), subject=F)
    for _ in range(3):
        r.add("pm", ho(F, "pm", "gate_plan", "needs_review", refs=[T1]), subject=F)
    cr = [{"sev": "minor", "msg": "split the task"}]
    r.add("gate_plan", ho(F, "gate_plan", "pm", "changes_requested", findings=cr), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "pm", "changes_requested", findings=cr), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)
    r.add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    r.add("gate_code", ho(T1, "gate_code", "qa", "approved"), subject=T1)
    r.add("qa", ho(T1, "qa", "pm", "done", verify=V), subject=T1)
    r.add("pm", ho(F, "pm", "human", "needs_human", open=["feature done, export + PR"]), subject=F)
    seq = [
        (F, "gate_spec"),
        (F, "pm"),
        (F, "tech"),
        (F, "pm"),
        (F, "gate_plan"),
        (F, "pm"),
        (F, "gate_plan"),
        (F, "pm"),
        (F, "gate_plan"),
        (T1, "dev"),
        (T1, "gate_code"),
        (T1, "qa"),
    ]
    for subj, role in seq:
        o.run_stage(stage_job(subj, role))
    queued = o.s.queue.jobs()  # type: ignore[attr-defined]
    (join,) = [j for j in queued if "tasks-done" in (j.idempotency_key or "")]
    assert not o.s.store.events.list(kind="feature.done")  # only once the join starts (tasks merged first)
    o.run_stage(join)  # the join
    o._feature_done(o.cfg.project("demo"), join)  # a re-leased join job does not repeat feature.done
    assert [c.role for c in r.calls].count("pm") == 5, "join pm never ran"
    reasons = [e.data.get("reason", "") for e in o.s.store.events.list(kind="escalated")]
    assert not any("max_visits" in x for x in reasons), reasons
    done = o.s.store.events.list(kind="feature.done")
    assert [e.subject for e in done] == [F] and done[0].data["tasks"] == [T1]
    causes = [e.data["cause"] for e in o.s.store.events.list(kind="escalated")]
    assert causes == ["needs_human"]


def test_human_resume_gets_a_fresh_visit_budget(tmp_path: Path) -> None:
    o = _orch(tmp_path, max_visits_without_progress=2)
    r = _r(o)
    for _ in range(4):
        r.add("dev", ho(T1, "dev", "pm", "blocked"), subject=T1)
        r.add("pm", ho(T1, "pm", "dev", "ready_for_dev"), subject=T1)
    o.run_stage(stage_job(T1, "dev"))
    o.run_stage(stage_job(T1, "pm"))
    o.run_stage(stage_job(T1, "dev"))
    o.run_stage(stage_job(T1, "pm"))
    capped = o.run_stage(stage_job(T1, "dev"))  # 3rd dev stage without progress → human, not run
    assert capped.next_role == "human" and [c.role for c in r.calls].count("dev") == 2
    assert o.s.store.events.list(kind="escalated")[-1].data["cause"] == "max_visits"
    resumed = o.run_stage(stage_job(T1, "dev"))  # a human re-enqueues: fresh budget
    assert resumed.next_role == "pm" and [c.role for c in r.calls].count("dev") == 3
