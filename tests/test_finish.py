"""pm `done` (FEAT-001 AC1-AC4): accepted only when the feature is complete, offered only where it works."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from factory import events as ev
from factory.contexts.null import NullContext
from factory.handoff import parse_handoff
from factory.models import Handoff, ProjectRef
from factory.orchestrator import Orchestrator, role_prompt
from factory.routing import target
from factory.runners.fake import FakeRunner
from factory.store import Store
from tests.fakes import FakeClock
from tests.helpers import ho, stage_job

FEAT, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"
PROJECT = ProjectRef(name="demo", repo_path=Path("."))


def _h(subject: str, frm: str, to: str, status: str, **extra: Any) -> Handoff:
    h, errs = parse_handoff(ho(subject, frm, to, status, **extra))
    assert h is not None, errs
    return h


def _done(subject: str = FEAT, **extra: Any) -> Handoff:
    return _h(subject, "pm", "human", "done", **extra)


def _qa_done(subject: str) -> Handoff:
    return _h(subject, "qa", "pm", "done")


def _store(ctx: NullContext, *handoffs: Handoff) -> None:
    for h in handoffs:
        ctx.submit_handoff(PROJECT, PROJECT.repo_path, h)


def _errors(ctx: NullContext, h: Handoff) -> list[str]:
    return ctx.validate(PROJECT, PROJECT.repo_path, h)


@pytest.fixture
def ctx(tmp_path: Path) -> NullContext:
    return NullContext(Store.open(tmp_path / "f.db").context, FakeClock())


def _plan_tasks(ctx: NullContext, *ids: str) -> None:
    _store(ctx, _h(FEAT, "pm", "dev", "ready_for_dev", refs=list(ids)))


def test_done_accepted_when_every_task_is_done(ctx: NullContext) -> None:
    _plan_tasks(ctx, T1, T2)
    _store(ctx, _qa_done(T1), _qa_done(T2))
    assert _errors(ctx, _done(refs=[T1])) == []


def test_done_without_tasks_needs_qa(ctx: NullContext) -> None:
    assert _errors(ctx, _done()) == [f"done: qa has not accepted {FEAT}"]
    _store(ctx, _qa_done(FEAT))
    assert _errors(ctx, _done()) == []
    _store(ctx, _h(FEAT, "dev", "gate_code", "ready_for_review"))  # moved back
    assert _errors(ctx, _done()) == [f"done: qa has not accepted {FEAT}"]


@pytest.mark.parametrize(("role", "blocks"), [("pm", False), ("tech", False), ("dev", True), ("qa", True)])
def test_failed_check_blocks_done_only_for_dev_and_qa(ctx: NullContext, role: str, blocks: bool) -> None:
    _store(ctx, _qa_done(FEAT), _h(FEAT, "system", role, "verify_failed"))
    assert bool(_errors(ctx, _done())) is blocks


@pytest.mark.parametrize(
    ("last", "status"),
    [
        (None, "todo"),
        (("dev", "gate_code", "ready_for_review"), "review"),
        (("dev", "pm", "blocked"), "blocked"),
        (("gate_code", "qa", "approved"), "qa"),
        (("qa", "dev", "qa_failed"), "doing"),
        (("system", "dev", "verify_failed"), "doing"),
    ],
)
def test_done_refused_with_unfinished_task(
    ctx: NullContext, last: tuple[str, str, str] | None, status: str
) -> None:
    _plan_tasks(ctx, T1, T2)
    _store(ctx, _qa_done(T1), *([_h(T2, *last)] if last else []))
    assert _errors(ctx, _done()) == [f"done: tasks not done: {T2} ({status})"]


@pytest.mark.parametrize("extra", [{"refs": [T2]}, {"tasks": [{"id": T2, "title": "more"}]}])
def test_done_refused_when_it_declares_a_new_task(ctx: NullContext, extra: dict[str, Any]) -> None:
    _plan_tasks(ctx, T1)
    _store(ctx, _qa_done(T1))
    assert _errors(ctx, _done(**extra)) == [f"done: tasks not done: {T2} (todo)"]


def test_done_refused_on_task_and_with_open(ctx: NullContext) -> None:
    _store(ctx, _qa_done(T1), _qa_done(FEAT))
    assert _errors(ctx, _done(T1)) == ["done: only on a feature (FEAT-…)"]
    assert _errors(ctx, _done(open=["ship it?"])) == ["done: open must be empty; questions need needs_human"]


def test_statuses_offer_done_only_to_pm_on_a_feature(ctx: NullContext) -> None:
    assert "done" in ctx.statuses("pm", FEAT)
    assert "done" not in ctx.statuses("pm", T1)
    assert "done" not in ctx.statuses("dev", FEAT)
    assert target("qa", "done") == "pm"
    assert "only if `done` is listed as allowed in this run" in " ".join(role_prompt("pm").split())


def test_ctxkit_does_not_offer_done(tmp_path: Path) -> None:
    pytest.importorskip("ctxkit")
    from factory.contexts.ctxkit import CtxkitContext

    store = Store.open(tmp_path / "f.db")
    assert "done" not in CtxkitContext(NullContext(store.context, FakeClock())).statuses("pm", FEAT)


def test_done_on_first_run(orch: Orchestrator) -> None:
    project = orch.cfg.project("demo")
    orch.s.context.submit_handoff(project, project.repo_path, _qa_done(FEAT))
    assert isinstance(orch.s.runner, FakeRunner)
    orch.s.runner.add("pm", ho(FEAT, "pm", "human", "done"), subject=FEAT)
    orch.run_stage(stage_job(FEAT, "pm"))
    [call] = orch.s.runner.calls
    assert "needs_review, done, needs_human." in call.prompt
    [accepted] = orch.s.store.events.list(kind=ev.HANDOFF_ACCEPTED)
    assert accepted.data["status"] == "done"


def test_early_done_gets_one_fixup_run(orch: Orchestrator) -> None:
    assert isinstance(orch.s.runner, FakeRunner)
    ready = ho(FEAT, "pm", "dev", "ready_for_dev", refs=[T1])
    orch.s.runner.add("pm", ho(FEAT, "pm", "human", "done", refs=[T1]), ready, subject=FEAT)
    result = orch.run_stage(stage_job(FEAT, "pm"))
    assert result.status == "routed" and result.next_role == "dev"
    _first, fix = orch.s.runner.calls
    assert f"done: tasks not done: {T1} (todo)" in fix.prompt
    assert "needs_review, done, needs_human." in fix.prompt
