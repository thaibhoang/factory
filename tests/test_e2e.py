"""Acceptance 2: one feature through every role with FakeRunner + MemoryQueue + the worker loop."""

from __future__ import annotations

from factory import events as ev
from factory.memqueue import MemoryQueue
from factory.models import Job
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeRunner
from factory.worker import work
from tests.helpers import ho

F, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"
VERIFY = {"cmd": "go test ./...", "result": "pass"}


def script(r: FakeRunner) -> None:
    r.add("ba", ho(F, "ba", "gate_spec", "needs_review"), subject=F)
    r.add("gate_spec", ho(F, "gate_spec", "pm", "approved"), subject=F)
    r.add("pm", ho(F, "pm", "tech", "ready_for_plan"), subject=F)
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)
    r.add(
        "dev",
        ho(T1, "dev", "gate_code", "ready_for_review", verify=VERIFY),
        ho(T1, "dev", "gate_code", "ready_for_review", verify=VERIFY, resolves=["F1"]),
        subject=T1,
    )
    r.add("dev", ho(T2, "dev", "gate_code", "ready_for_review", verify=VERIFY), subject=T2)
    r.add(
        "gate_code",
        ho(
            T1,
            "gate_code",
            "dev",
            "changes_requested",
            findings=[{"id": "F1", "sev": "major", "ref": "FEAT-012.AC1", "msg": "no error path"}],
        ),
        ho(T1, "gate_code", "qa", "approved", closed=["F1"]),
        subject=T1,
    )
    r.add("gate_code", ho(T2, "gate_code", "qa", "approved"), subject=T2)
    r.add("qa", ho(T1, "qa", "pm", "done", verify=VERIFY), subject=T1)
    r.add("qa", ho(T2, "qa", "pm", "done", verify=VERIFY), subject=T2)
    r.add("pm", ho(F, "pm", "human", "needs_human", next="merge the feature PR"), subject=F)


def test_feature_flows_through_all_roles(orch: Orchestrator) -> None:
    s = orch.s
    runner, queue = s.runner, s.queue
    assert isinstance(runner, FakeRunner) and isinstance(queue, MemoryQueue)
    script(runner)
    queue.enqueue(Job(id="J0", project="demo", subject=F, role="ba"))

    for _ in range(40):
        if work(orch, once=True) == 0:
            break
    assert runner.pending() == 0

    calls = [(c.role, c.subject) for c in runner.calls]
    assert calls[:5] == [("ba", F), ("gate_spec", F), ("pm", F), ("tech", F), ("gate_plan", F)]
    assert calls.count(("dev", T1)) == 2 and calls.count(("gate_code", T1)) == 2
    assert calls[-1] == ("pm", F)  # join: pm on the feature only after both tasks are done
    assert len(calls) == 14

    project = orch.cfg.project("demo")
    wt = project.repo_path
    assert s.context.tasks(project, wt, F) == {T1: "done", T2: "done"}
    f1 = s.context.findings(project, wt, T1)
    assert [(f.id, f.state, f.rounds) for f in f1] == [("T-012-01.F1", "closed", 0)]

    routes = s.store.events.list(kind=ev.ROUTE_DECIDED)
    qa_routes = [e for e in routes if e.role == "qa"]
    assert {e.subject for e in qa_routes} == {T1, T2} and all(e.data["next_role"] == "pm" for e in qa_routes)
    done = s.store.events.list(kind=ev.TASK_DONE)
    assert [e.data["pending"] for e in done][-1] == []
    assert [e.subject for e in s.store.events.list(kind=ev.ESCALATED)] == [F]  # final pm → human

    runs = s.store.runs.list(project="demo")
    assert len(runs) == 14 and all(r["status"] == "ok" and r["handoff_id"] for r in runs)
    assert all(j.state == "done" for j in queue.jobs())
    assert len(s.store.events.list(kind=ev.RUN_FINISHED)) == 14
