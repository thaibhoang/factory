"""No-progress loop cap (ARCHITECTURE §6): monotonic milestones per subject.

Each subject has a high-water mark `(milestone, done_tasks)`. Progress = the mark strictly increases: a
milestone reached for the first time, or one more task of a feature done. Re-reaching a milestone (a gate
approving again inside a qa_failed lap) is not progress. An `escalated` or `approval.requested` event
on the subject resets the visit count (a human resumes with a fresh budget) but not the mark.
"""

from __future__ import annotations

from collections.abc import Iterable

from factory import events as ev
from factory.models import FEATURE_RE, Event

# (role, status) -> milestone ordinal, by subject kind
FEATURE_MILESTONES = {
    ("ba", "spec_ready"): 1,
    ("gate_spec", "approved"): 1,
    ("tech", "plan_ready"): 2,
    ("gate_plan", "approved"): 3,
    ("pm", "ready_for_dev"): 3,  # small feature: pm sends it straight to dev
    ("dev", "ready_for_review"): 4,  # feature built without tasks
    ("gate_code", "approved"): 5,
    ("qa", "done"): 6,
}
TASK_MILESTONES = {
    ("dev", "ready_for_review"): 1,
    ("gate_code", "approved"): 2,
    ("qa", "done"): 3,
}


def visits_without_progress(events: Iterable[Event], subject: str, role: str) -> int:
    """Stages of `role` on `subject` since its high-water mark last rose (or since a human was last asked).

    `events`: `handoff.accepted`, `route.decided`, `escalated` and `approval.requested` events of the subject
    and, for a feature, of its tasks, in order (`EventRepo.subject_tree`)."""
    table = FEATURE_MILESTONES if FEATURE_RE.match(subject) else TASK_MILESTONES
    mark = (0, 0)
    done_tasks: set[str] = set()
    n = 0
    progressed = False  # the next route.decided on the subject belongs to the stage that made progress
    for e in events:
        if e.kind in (ev.ESCALATED, ev.APPROVAL_REQUESTED) and e.subject == subject:
            n = 0
        elif e.kind == ev.ROUTE_DECIDED and e.subject == subject:
            if e.role == role and not progressed:
                n += 1
            progressed = False
        elif e.kind == ev.HANDOFF_ACCEPTED:
            status = e.data.get("status")
            if e.subject == subject:
                new = (max(mark[0], table.get((e.role or "", str(status)), 0)), mark[1])
            elif e.role == "qa" and status == "done" and e.subject:  # a task of this feature
                done_tasks.add(e.subject)
                new = (mark[0], len(done_tasks))
            else:
                continue
            if new > mark:
                mark, n = new, 0
                progressed = e.subject == subject
    return n
