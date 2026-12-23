"""Round-4 reviewer repros (adopted): each failed on 0db6a29."""

from __future__ import annotations

from pathlib import Path

from factory import events as ev
from factory.models import Job, ProjectRef, StageResult
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import MERGE_FAILED, DurableWorker
from factory.system import GitCli, SubprocessProc
from tests.fakes import make_config, make_services
from tests.queue.conftest import StubOrch, qjob
from tests.queue.test_mergeq import git, mq, repo  # noqa: F401  (fixture)

T1, T2 = "T-001-01", "T-001-02"


# R4.1 — a merged task that is reopened keeps its merge record while its new work is unmerged. The join
# hold ("pm on a feature waits until every task with a job is merged") reads only the record, so when the
# re-merge fails (verify red / conflict → escalated to a human), the next wave's pm join is not held and pm
# runs on a feature that lacks T1's new work. (The same gap opens a race window between the qa job's staged
# commit and its merge in `_after` with workers >= 2, and lets fan-out batches skip a reopened task's work.)
def test_join_waits_for_a_failed_re_merge_of_new_work(tmp_path: Path, repo: ProjectRef) -> None:  # noqa: F811
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        projects={"demo": {"repo_path": str(repo.repo_path)}},
        queue={"kind": "sqlite", "poll_s": 0.01, "merge_verify": ["sh", "-c", "test ! -f bad.txt"]},
        worker={"kind": "durable"},
    )
    (repo.repo_path / "Makefile").write_text("verify:\n\ttrue\n")  # fallback verify needs a Makefile
    git(repo.repo_path, "add", "-A")
    git(repo.repo_path, "commit", "-q", "-m", "make")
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
            if join_key:  # what Orchestrator._enqueue_next does when no task is pending
                j = q.enqueue(
                    Job(id="", project="demo", subject="FEAT-001", role="pm", idempotency_key=join_key)
                )
                enq = [j.id]
            return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=enq)

        return fn

    # wave 1: T1 merged and recorded; the wave-1 join ran
    orch = StubOrch(s, cfg, qa_done("first.txt", None))
    q.enqueue(qjob(id="JQ1", subject=T1, role="qa"))
    assert w.work(orch, once=True) == 1
    assert q.repo.merged_tasks("demo", "FEAT-001") == {T1}
    # wave 2 (pm follow-up re-plan reopens T1): T1's new work fails verify on merge → escalated
    orch.events.clear()
    orch.fn = qa_done("bad.txt", "FEAT-001:pm:tasks-done:wave2")
    q.enqueue(qjob(id="JQ2", subject=T1, role="qa"))
    assert w.work(orch, once=True) == 1
    assert MERGE_FAILED in orch.kinds() and ev.ESCALATED in orch.kinds()
    join = next(j for j in q.jobs(state="queued") if j.subject == "FEAT-001" and j.role == "pm")
    assert q.hold_reason(join) is not None, (
        "pm join is leasable although T1's new work was never merged (re-merge escalated); "
        f"merged_tasks={q.repo.merged_tasks('demo', 'FEAT-001')}"
    )


# R4.2 (minor) — crash after the re-merge commit, before record_merge: the re-run passes the OLD recorded
# SHA, the task tip is now an ancestor of HEAD, so merge_task returns `already` with the old SHA. The record
# stays stale and no task.merged is ever emitted for the second (verified) merge.
def test_rerun_after_unrecorded_re_merge_reports_the_new_merge(tmp_path: Path, repo: ProjectRef) -> None:  # noqa: F811
    from factory.queue.worktrees import WorktreeManager

    proc = SubprocessProc()
    mgr = WorktreeManager(GitCli(proc), proc, tmp_path / "wt")
    task = mgr.ensure(repo, T1)
    (task / "b.txt").write_text("b\n")
    m = mq(mgr, verifier=lambda p, wt, b: (True, "ok"))
    first = m.merge_task(repo, T1)
    assert first.ok and first.sha
    (task / "fix.txt").write_text("fix\n")
    second = m.merge_task(repo, T1, recorded=first.sha)
    assert second.ok and not second.already and second.sha != first.sha
    # SIGKILL here: record_merge(second.sha) never ran; the qa job is re-leased
    again = m.merge_task(repo, T1, recorded=first.sha)
    head = git(mgr.path(repo, "FEAT-001"), "rev-parse", "HEAD").strip()
    assert again.ok and again.sha == head, (
        f"re-run kept the stale SHA {again.sha[:8] if again.sha else None} (already={again.already}); "
        f"feature HEAD {head[:8]} holds the unrecorded merge"
    )
