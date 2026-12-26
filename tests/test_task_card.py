"""The null context puts a task's card in its pack: no task file holds it."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.contexts.null import NullContext
from factory.models import Handoff, ProjectRef, TaskCard
from factory.store import Store
from tests.fakes import FakeClock


def _handoff(subject: str, from_role: str, to: str, status: str, cards: list[TaskCard]) -> Handoff:
    return Handoff.model_validate(
        {"subject": subject, "from": from_role, "to": to, "status": status, "tasks": cards}
    )


@pytest.mark.parametrize("role", ["dev", "gate_code", "qa", "pm"])
def test_card_is_in_the_pack_after_the_plan_gate(tmp_path: Path, role: str) -> None:
    store = Store.open(tmp_path / "db.sqlite")
    try:
        ctx = NullContext(store.context, FakeClock())
        proj = ProjectRef(name="demo", repo_path=tmp_path, stack="go")
        cards = [
            TaskCard(id="T-001-01", title="Delete safely", acs=["AC1", "AC7"], code=["a/x.py"]),
            TaskCard(id="T-001-02", title="Sweep", acs=["AC9"], after=["T-001-01"]),
        ]
        ctx.submit_handoff(proj, tmp_path, _handoff("FEAT-001", "pm", "gate_plan", "needs_review", cards))
        # the newest handoff of the feature, the only one a pack shows, has no cards
        ctx.submit_handoff(proj, tmp_path, _handoff("FEAT-001", "gate_plan", "dev", "approved", []))
        text = ctx.pack(proj, tmp_path, role, "T-001-01", {}).text
        assert "## Your task: T-001-01 — Delete safely" in text
        assert "AC1, AC7" in text and "a/x.py" in text and "Sweep" not in text
        assert "Runs after: T-001-01" in ctx.pack(proj, tmp_path, role, "T-001-02", {}).text
        assert "## Your task" not in ctx.pack(proj, tmp_path, role, "FEAT-001", {}).text
        assert "## Your task" not in ctx.pack(proj, tmp_path, role, "T-001-09", {}).text  # no card
    finally:
        store.close()


def test_task_without_a_card_is_pointed_to_the_plan(tmp_path: Path) -> None:
    """`tech` writes the task split into the plan and lists only the ids in its handoff."""
    store = Store.open(tmp_path / "db.sqlite")
    try:
        ctx = NullContext(store.context, FakeClock())
        proj = ProjectRef(name="demo", repo_path=tmp_path, stack="go")
        spec, plan = "docs/specs/FEAT-001.md", "docs/specs/FEAT-001-plan.md"
        for role, refs in (
            ("ba", [spec, "docs/ROADMAP.md"]),
            ("tech", [f"{spec}#ac", plan, "T-001-01"]),
        ):
            h = _handoff("FEAT-001", role, "gate_plan" if role == "tech" else "gate_spec", "needs_review", [])
            ctx.submit_handoff(proj, tmp_path, h.model_copy(update={"refs": refs}))
        text = ctx.pack(proj, tmp_path, "dev", "T-001-01", {}).text
        assert f"## Your task: T-001-01\n- Scope, files and ACs: read the task in: {spec}, {plan}\n" in text
    finally:
        store.close()
