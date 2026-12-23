"""Core-3: passing-check notes reach the next stage, label normalization, pm/tech prompt card fields."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from factory.models import GateOutcome
from factory.orchestrator import (
    CHECK_NOTES_MAX_CHARS,
    Orchestrator,
    check_notes,
    normalize_labels,
    role_prompt,
)
from factory.runners.fake import FakeRunner
from tests.fakes import make_config, make_services
from tests.helpers import ho, stage_job
from tests.test_core2 import _meta_orch

F, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"
V = {"cmd": "go test ./...", "result": "pass"}


def _orch(tmp_path: Path) -> Orchestrator:
    cfg = make_config(tmp_path)
    return Orchestrator(cfg, make_services(tmp_path, cfg))


def _r(o: Orchestrator) -> FakeRunner:
    assert isinstance(o.s.runner, FakeRunner)
    return o.s.runner


def _next(o: Orchestrator, enqueued: list[str]) -> Any:
    [j] = [j for j in o.s.queue.jobs() if j.id in enqueued]  # type: ignore[attr-defined]
    return j


def test_passing_check_summary_reaches_gate_code(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    o.s.hooks.add_after_agent(
        lambda c, r, h: (
            GateOutcome(passed=True, summary="evidence: unproven (no test touches AC2)")
            if c.plan.role == "dev"
            else None
        )
    )
    r = _r(o)
    r.add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    r.add("gate_code", ho(T1, "gate_code", "qa", "approved"), subject=T1)
    dev = o.run_stage(stage_job(T1, "dev"))
    gate_job = _next(o, dev.enqueued)
    assert gate_job.payload["check_notes"] == "- evidence: unproven (no test touches AC2)"
    gate = o.run_stage(gate_job)
    assert (
        "evidence: unproven" in r.calls[1].prompt
        and "Factory checks on the previous stage" in r.calls[1].prompt
    )
    assert "check_notes" not in _next(o, gate.enqueued).payload  # one hop only, not carried further
    assert "Factory checks on the previous stage" not in r.calls[0].prompt


def test_check_notes_skip_failed_and_empty_and_truncate() -> None:
    outs = [GateOutcome(passed=True, summary=" "), GateOutcome(passed=False, summary="red build")]
    assert check_notes(outs) == ""
    long = check_notes([GateOutcome(passed=True, summary="x" * 5000)])
    assert len(long) == CHECK_NOTES_MAX_CHARS and long.endswith("…")


@pytest.mark.parametrize(
    "raw,want",
    [
        ({"team": "a", "n": 3}, {"team": "a", "n": "3"}),
        (["trivial", "docs"], {"trivial": "true", "docs": "true"}),
        ("trivial", {"trivial": "true"}),
        (5, {}),
        (None, {}),
        ({"bad": {"nested": 1}, "ok": True}, {"ok": "True"}),
    ],
)
def test_normalize_labels(raw: object, want: dict[str, str]) -> None:
    assert normalize_labels(raw) == want


def test_fan_out_survives_malformed_labels(tmp_path: Path) -> None:
    o = _meta_orch(tmp_path, {T1: {"labels": ["trivial"]}, T2: {"labels": 7}})
    r = _r(o)
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)
    o.run_stage(stage_job(F, "tech", labels="team-a"))
    res = o.run_stage(stage_job(F, "gate_plan", labels=["team-a"]))
    jobs = {j.subject: j for j in o.s.queue.jobs() if j.id in res.enqueued}  # type: ignore[attr-defined]
    assert jobs[T1].payload["labels"] == {"team-a": "true", "trivial": "true"}
    assert jobs[T2].payload["labels"] == {"team-a": "true"}
    [run] = [x for x in o.s.store.runs.list() if x["role"] == "gate_plan"]
    assert '"team-a": "true"' in run["labels"]


@pytest.mark.parametrize("role", ["pm", "tech"])
def test_planner_prompts_ask_for_card_meta(role: str) -> None:
    text = role_prompt(role)
    for key in ("`acs`", "`code`", "`after`", "`labels`", "trivial"):
        assert key in text
    assert len(text.splitlines()) <= 40
