"""Routing table (ctxkit `handoff_to` defaults, ARCHITECTURE §6)."""

from __future__ import annotations

from factory.models import HUMAN, SYSTEM

SPEC_READY = frozenset({("gate_spec", "approved"), ("ba", "spec_ready")})  # the spec leaves the spec phase
REVIEWED_FROM = "$reviewed.from"  # gate_plan sends changes back to whoever asked for the review
SAME_ROLE = "$same"  # system verify_failed goes back to the author role
NEEDS_HUMAN = "needs_human"
VERIFY_FAILED = "verify_failed"
APPROVING = frozenset({"approved", "done"})
# pm closes a feature. Not in ROUTES: only a context that can check the claim offers it (`finish`).
FINISH = ("pm", "done")

ROUTES: dict[str, dict[str, str]] = {
    "ba": {"spec_ready": "pm", "needs_review": "gate_spec"},
    "pm": {"ready_for_plan": "tech", "ready_for_dev": "dev", "needs_review": "gate_plan"},
    "tech": {"plan_ready": "pm", "needs_review": "gate_plan"},
    "dev": {"ready_for_review": "gate_code", "blocked": "pm"},
    "gate_spec": {"approved": "pm", "changes_requested": "ba"},
    "gate_plan": {"approved": "dev", "changes_requested": REVIEWED_FROM},
    "gate_code": {"approved": "qa", "changes_requested": "dev"},
    "qa": {"done": "pm", "qa_failed": "dev"},
    SYSTEM: {VERIFY_FAILED: SAME_ROLE},
}


def allowed_statuses(role: str, *, finish: bool = False) -> list[str]:
    done = [FINISH[1]] if finish and role == FINISH[0] else []
    return [*ROUTES.get(role, {}), *done, NEEDS_HUMAN]


def target(
    role: str, status: str, *, reviewed_from: str | None = None, same_role: str | None = None
) -> str | None:
    """Next role for (role, status); None when the status is not allowed for the role."""
    if status == NEEDS_HUMAN or (role, status) == FINISH:
        return HUMAN
    to = ROUTES.get(role, {}).get(status)
    if to == REVIEWED_FROM:
        return reviewed_from or "pm"
    if to == SAME_ROLE:
        return same_role
    return to
