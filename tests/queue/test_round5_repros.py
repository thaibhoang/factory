"""Round-5 reviewer repros (adopted): each failed on 7a90d48."""

from __future__ import annotations

import stat
from pathlib import Path

from factory import events as ev
from factory.models import Job, ProjectRef, StageResult
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import MERGE_FAILED, DurableWorker
from factory.system import GitCli, SubprocessProc
from tests.fakes import FakeClock, make_config, make_services
from tests.queue.conftest import StubOrch, make_queue, qjob
from tests.queue.test_mergeq import git, repo  # noqa: F401  (fixture)

T1, T2, T3 = "T-001-01", "T-001-02", "T-001-03"


# R5.1 — `unrecord` runs only after both commit_all calls and the ancestor check. A re-merge that fails
# before that point (reason "dirty": the task's work commit is rejected, e.g. by the project's pre-commit
# hook or a stale index.lock after a crash; or reason "error": ensure/abort_interrupted/_is_ancestor raise)
# keeps the OLD generation's record. The qa job then completes, so the task has no live job, and
# `_merged_now` counts it as merged: the next wave's pm join is released without the task's new work.
def test_join_waits_when_re_merge_fails_before_unrecord(tmp_path: Path, repo: ProjectRef) -> None:  # noqa: F811
    hook = repo.repo_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ntest ! -f bad.txt\n")  # a project hook that rejects some commits
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        projects={"demo": {"repo_path": str(repo.repo_path)}},
        queue={"kind": "sqlite", "poll_s": 0.01, "merge_verify": []},
        worker={"kind": "durable"},
    )
    proc = SubprocessProc()
    s = make_services(tmp_path, cfg, proc=proc, git=GitCli(proc))
    q = s.queue
    assert isinstance(q, SqliteQueue)
    w = s.worker
    assert isinstance(w, DurableWorker)
    wt = tmp_path / "state" / "wt" / "demo" / T1

    def qa_done(name: str, join_key: str | None):
        def fn(job: Job) -> StageResult:
            (wt / name).write_text(name + "\n")
            enq = []
            if join_key:
                j = q.enqueue(
                    Job(id="", project="demo", subject="FEAT-001", role="pm", idempotency_key=join_key)
                )
                enq = [j.id]
            return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=enq)

        return fn

    orch = StubOrch(s, cfg, qa_done("first.txt", None))  # wave 1: T1 merged and recorded
    q.enqueue(qjob(id="JQ1", subject=T1, role="qa"))
    assert w.work(orch, once=True) == 1
    old = q.repo.merge_sha("demo", T1)
    assert old is not None
    orch.events.clear()  # wave 2: reopened T1's new work cannot be committed → merge.failed (dirty)
    orch.fn = qa_done("bad.txt", "FEAT-001:pm:tasks-done:wave2")
    q.enqueue(qjob(id="JQ2", subject=T1, role="qa"))
    assert w.work(orch, once=True) == 1
    assert MERGE_FAILED in orch.kinds() and ev.ESCALATED in orch.kinds()
    feat = tmp_path / "state" / "wt" / "demo" / "FEAT-001"
    assert not (feat / "bad.txt").exists()  # the new work is not in the feature branch
    join = next(j for j in q.jobs(state="queued") if j.subject == "FEAT-001" and j.role == "pm")
    assert q.hold_reason(join) is not None, (
        f"pm join is leasable: T1's old record {old[:8]} still stands although its new work failed to merge "
        f"(merge_sha={q.repo.merge_sha('demo', T1)})"
    )


# R5.2 — a reopened task whose new generation stops before qa (dev ran, then gate_code escalated to a human,
# or dev verify_failed rounds / max_visits): its old record stands and it has no live job, so it counts as
# merged. A later fan-out batch that overlaps it is released, while a first-generation task in the same state
# (no record) would keep that batch held. Record-for-current-generation semantics hold it.
def test_fanout_holds_on_reopened_task_whose_new_generation_escalated(tmp_path: Path) -> None:
    clock = FakeClock()
    q = make_queue(tmp_path, clock, max_concurrent=None)
    heads = {T1: "t1-gen1"}  # adapted: the task heads the plugin reads through the Git port
    q.task_heads = lambda project, feature, check: dict(heads)
    q.enqueue(qjob(id="D1", subject=T1, role="dev", payload={"files": ["api/**"]}))  # generation 1
    assert (j := q.lease("w", ["stage"], 60)) is not None and j.id == "D1"
    q.complete("D1")
    q.repo.record_merge("demo", "FEAT-001", T1, "sha-gen1", clock.now(), task_head="t1-gen1")
    # re-plan reopens T1 (same files) and adds T3, which overlaps it (later batch)
    q.enqueue(
        qjob(id="D1b", subject=T1, role="dev", payload={"files": ["api/**"]}, idempotency_key="T1:dev:H2")
    )
    q.enqueue(qjob(id="D3", subject=T3, role="dev", payload={"files": ["api/x.go"]}))
    assert (j := q.lease("w", ["stage"], 60)) is not None and j.id == "D1b"
    assert q.lease("w", ["stage"], 60) is None  # T3 held while T1's new generation runs: right
    heads[T1] = "t1-gen2"  # the worker commits the new generation's work after the stage
    q.complete("D1b")  # dev ready_for_review → gate_code job; gate_code escalates (rounds) → no next job
    q.enqueue(qjob(id="G1", subject=T1, role="gate_code"))
    assert (j := q.lease("w", ["stage"], 60)) is not None and j.id == "G1"
    q.complete("G1")
    nxt = q.lease("w", ["stage"], 60)
    assert nxt is None, f"{nxt and nxt.subject} released: T1's unmerged new generation counts as merged"
