"""Loop cap: monotonic progress (table test) and the qa-fail cycle repros R13/R13b from the round-4 review."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from factory import events as ev
from factory.models import Event
from factory.orchestrator import Orchestrator
from factory.progress import visits_without_progress
from factory.runners.fake import FakeRunner
from tests.fakes import T0, FakeClock, make_config, make_services
from tests.helpers import ho, stage_job

V = {"cmd": "go test ./...", "result": "pass"}
CYCLES = 8  # the old lifetime cap stopped qa at its 5th stage; the new cap is reset by every gate approval


# -- table test of the progress rule (pure function over the event log)

F, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"


def stage(subject: str, role: str, status: str) -> list[Event]:
    """One stage that reached routing: handoff.accepted then route.decided."""
    def mk(kind: str, **d: str) -> Event:
        return Event(id=kind, ts=T0, kind=kind, project="p", subject=subject, role=role, data=d)

    return [mk(ev.HANDOFF_ACCEPTED, status=status), mk(ev.ROUTE_DECIDED)]


def flow(*steps: tuple[str, str, str]) -> list[Event]:
    return [e for st in steps for e in stage(*st)]


ESC = [Event(id="esc", ts=T0, kind=ev.ESCALATED, project="p", subject=T1, data={"cause": "max_visits"})]
QA_LAP = [(T1, "dev", "ready_for_review"), (T1, "gate_code", "approved"), (T1, "qa", "qa_failed")]

CASES = {
    # name: (events, subject, role, expected visits without progress)
    "normal task flow": (flow(*QA_LAP[:2], (T1, "qa", "done")), T1, "qa", 0),
    "qa_failed loop": (flow(*QA_LAP * 4), T1, "dev", 3),  # only the 1st lap reached new milestones
    "qa_failed loop, qa": (flow(*QA_LAP * 4), T1, "qa", 4),
    "verify-fail loop": (flow(*[(T1, "dev", "verify_failed")] * 3), T1, "dev", 3),
    "blocked<->pm loop": (flow(*[(T1, "dev", "blocked"), (T1, "pm", "ready_for_dev")] * 4), T1, "pm", 4),
    "pm join with many tasks": (
        flow(
            (F, "gate_spec", "approved"),
            (F, "pm", "ready_for_plan"),
            (F, "tech", "plan_ready"),
            (F, "pm", "needs_review"),
            (F, "gate_plan", "changes_requested"),
            (F, "pm", "needs_review"),
            (F, "gate_plan", "approved"),
            *[(t, "qa", "done") for t in (T1, T2, "T-012-03", "T-012-04", "T-012-05")],
        ),
        F,
        "pm",
        0,
    ),
    "same task done twice is no progress": (
        flow(
            (F, "gate_plan", "approved"),
            (T1, "qa", "done"),
            (F, "pm", "needs_review"),
            (T1, "qa", "done"),
            (F, "pm", "needs_review"),
        ),
        F,
        "pm",
        2,
    ),
    "human resume resets the count, not the mark": (
        flow(*QA_LAP * 3) + ESC + flow(*QA_LAP),
        T1,
        "dev",
        1,
    ),
}


@pytest.mark.parametrize("name", list(CASES))
def test_progress_table(name: str) -> None:
    events, subject, role, want = CASES[name]
    assert visits_without_progress(events, subject, role) == want


# -- end-to-end repros (round-4 review)


def _cycle(o: Orchestrator, t: str) -> list[str | None]:
    nexts: list[str | None] = []
    for _ in range(CYCLES):
        for role in ("dev", "gate_code", "qa"):
            nexts.append(o.run_stage(stage_job(t, role)).next_role)
            if nexts[-1] == "human":
                return nexts
    return nexts


def test_R13_qa_fail_loop_with_fresh_findings_never_escalates(tmp_path: Path) -> None:
    """NullContext. dev -> gate_code approved -> qa qa_failed with a NEW major finding each cycle (dev fixed
    one thing, qa finds the next — or the LLM rewords it without an id). No id repeats, so rounds stay 0;
    gate_code `approved` is a PROGRESS status, so `_visits_without_progress` resets every cycle."""
    T = "T-012-01"
    cfg = make_config(tmp_path)
    o = Orchestrator(cfg, make_services(tmp_path, cfg))
    r = o.s.runner
    assert isinstance(r, FakeRunner)
    for i in range(CYCLES):
        r.add("dev", ho(T, "dev", "gate_code", "ready_for_review", verify=V), subject=T)
        r.add("gate_code", ho(T, "gate_code", "qa", "approved"), subject=T)
        qf = [{"sev": "major", "ref": "AC1", "msg": f"edge case {i} fails"}]
        r.add("qa", ho(T, "qa", "dev", "qa_failed", findings=qf), subject=T)
    nexts = _cycle(o, T)
    runs = [c.role for c in r.calls]
    assert "human" in nexts, f"{runs.count('qa')} qa runs, {len(runs)} paid runs, never escalated"


CTXKIT = str(Path(sys.executable).parent / "ctxkit")


def _sh(cwd: Path, *args: str, stdin: str = "") -> None:
    subprocess.run(args, cwd=cwd, input=stdin, text=True, check=True, capture_output=True)


def test_R13b_ctxkit_qa_loop_same_defect_never_escalates(tmp_path: Path) -> None:
    """R7's cycle (qa reports the SAME defect every cycle) under CtxkitContext. dev claims it, gate_code's
    approval closes it, qa's re-report gets a new id with rounds 0, so the rounds rule never fires; only the
    no-progress cap can stop it (gate_code re-approving is not progress)."""
    pytest.importorskip("ctxkit")
    from factory.contexts.ctxkit import CtxkitContext
    from factory.contexts.null import NullContext
    from factory.store import Store

    repo = tmp_path / "repo"
    repo.mkdir()
    _sh(repo, "git", "init", "-q", "-b", "main")
    _sh(repo, CTXKIT, "init", "--no-hooks")
    spec = (
        "## Context\nOwners log in.\n## Acceptance criteria\n- **AC1**: Given a phone, when OTP, then SMS.\n"
    )
    _sh(
        repo, CTXKIT, "write", "create", "feature", "--role", "ba", "--meta", '{"title": "Login"}', stdin=spec
    )
    meta = '{"title": "POST /otp", "acs": ["FEAT-001.AC1"]}'
    _sh(repo, CTXKIT, "write", "create", "task:FEAT-001", "--role", "pm", "--meta", meta)
    T = "T-001-01"
    cfg = make_config(
        tmp_path, projects={"demo": {"repo_path": str(repo), "base_branch": "main", "stack": "go"}}
    )
    clock = FakeClock()
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, clock))
    o = Orchestrator(cfg, make_services(tmp_path, cfg, store=store, clock=clock, context=ctx))
    r = o.s.runner
    assert isinstance(r, FakeRunner)
    qf = [{"sev": "major", "ref": "FEAT-001.AC1", "msg": "OTP is not re-sent on retry"}]  # same defect
    for i in range(CYCLES):  # ctxkit forbids approving over an open major, so dev claims qa's latest finding
        res = {"resolves": [f"F{i}"]} if i else {}  # ctxkit numbers qa's re-report F1, F2, ... (closed ids
        r.add(
            "dev", ho(T, "dev", "gate_code", "ready_for_review", verify=V, **res), subject=T
        )  # never reopen)
        r.add("gate_code", ho(T, "gate_code", "qa", "approved"), subject=T)
        r.add("qa", ho(T, "qa", "dev", "qa_failed", findings=qf, verify=V), subject=T)
    nexts = _cycle(o, T)
    runs = [c.role for c in r.calls]
    inv = [e.data for e in o.s.store.events.list(kind="handoff.invalid")]
    assert not inv, inv  # the flow itself is valid
    assert "human" in nexts, f"{runs.count('qa')} qa runs, {len(runs)} paid runs, never escalated"
