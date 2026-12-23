"""Round-1 review repros (reviews/cost/round-1.md), adopted as regression tests. All failed on 78f0d00."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from factory.cost.config import CostConfig, LoopConfig
from factory.cost.loopdetect import LoopDetector
from factory.ids import new_id
from factory.models import AgentResult, Event, RunPlan, Usage
from factory.store.cost import CostRepo, RunCost
from tests.cost.helpers import build, turn
from tests.helpers import stage_job

_n = 0


def asst(name: str, inp: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
    global _n
    _n += 1
    return {
        "type": "assistant",
        "parent_tool_use_id": parent,
        "message": {
            "id": f"m{_n}",
            "content": [{"type": "tool_use", "id": f"t{_n}", "name": name, "input": inp}],
        },
    }


def err(text: str) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": f"t{_n}", "content": text, "is_error": True}]
        },
    }


def run(events: list[dict[str, Any]], cap: int = 100) -> Any:
    det = LoopDetector(LoopConfig(), cap)
    for e in events:
        if (loop := det.feed(e)) is not None:
            return loop
    return None


# F1.1 — same_failure fires on three *different* commands that fail with the same generic text
def test_generic_errors_of_different_calls_are_not_a_loop() -> None:
    events = [
        asst("Bash", {"command": "grep -rn TODO internal/"}),
        err("Exit code 1"),
        asst("Bash", {"command": "grep -rn FIXME internal/"}),
        err("Exit code 1"),
        asst("Bash", {"command": "test -f go.sum"}),
        err("Exit code 1"),
    ]
    assert run(events) is None
    events = [
        asst("Read", {"file_path": f"/w/{p}"})
        if i % 2 == 0
        else err("<tool_use_error>File does not exist.</tool_use_error>")
        for p in ("a.go", "b.go", "c.go")
        for i in (0, 1)
    ]
    assert run(events) is None


# F1.2 — same_call does not normalize the input: Bash `description` defeats it
def test_same_command_with_different_descriptions_is_same_call() -> None:
    descs = ["Run tests", "Run the tests again", "Re-run tests", "Run tests once more"]
    loop = run([asst("Bash", {"command": "go test ./...", "description": d}) for d in descs])
    assert loop is not None and loop.rule == "same_call"


# F1.3 — subagent (Task) events count as main-thread turns: turn_cap kills before claude's own --max-turns
def test_subagent_messages_do_not_count_as_turns() -> None:
    events = [asst("Task", {"prompt": "explore"})]
    events += [asst("Read", {"file_path": f"f{i}"}, parent="t1") for i in range(5)]
    assert run(events, cap=3) is None


# F1.4 — qa `labels.trivial` never reaches the qa stage: payload labels are not carried to the next job
@pytest.mark.xfail(
    strict=True, reason="CORE-REQUEST: carry job payload `labels` into RunPlan.labels/next job"
)
def test_trivial_label_reaches_the_qa_job(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    runner.add("gate_code", turn("T-001-01", "gate_code", "qa", "approved"))
    res = orch.run_stage(stage_job("T-001-01", "gate_code", labels={"trivial": True}))
    job = s.queue.lease("t", ["stage"], 60)
    assert job is not None and job.id in res.enqueued and job.role == "qa"
    runner.add("qa", turn("T-001-01", "qa", "pm", "done"))
    orch.run_stage(job)
    assert runner.calls[-1].model == "haiku"


# F1.5 — with the plugin loaded and no `budget:` section nothing is bounded (F5.1 backstop off by default)
def test_default_config_bounds_a_feature() -> None:
    b = CostConfig().budget
    assert b.per_feature_usd is not None and b.global_day_usd is not None


# F1.6 — an estimated (killed) run on a model without a price is counted as $0 toward every budget
def test_unpriced_estimated_run_is_not_free(tmp_path: Path) -> None:
    orch, s, _ = build(tmp_path)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    plan = RunPlan(
        run_id="R-x",
        project=orch.cfg.project("demo"),
        role="dev",
        subject="T-001-01",
        worktree=tmp_path,
        model="claude-fable-5-2",
        max_turns=10,
        timeout_s=60,
    )
    s.store.runs.start(plan, job_id=None, started_at=now)
    u = Usage(input_tokens=2_000_000, output_tokens=200_000)
    s.store.runs.finish("R-x", AgentResult(status="killed", usage=u, usage_estimated=True), finished_at=now)
    s.events.emit(
        Event(
            id=new_id("E", now),
            ts=now,
            kind="run.finished",
            project="demo",
            subject="T-001-01",
            role="dev",
            run_id="R-x",
            data={
                "status": "killed",
                "cost_usd": 0.0,
                "input_tokens": 2_000_000,
                "output_tokens": 200_000,
                "model_used": "claude-fable-5-2",
                "usage_estimated": True,
            },
        )
    )
    rc = CostRepo(s.store.db).get("R-x")
    assert isinstance(rc, RunCost) and rc.cost_usd == pytest.approx(2 * 5 + 0.2 * 25)  # priced as opus
    assert [e.data for e in s.store.events.list(kind="cost.unpriced")] == [
        {"model": "claude-fable-5-2", "priced_as": "opus"}
    ]
