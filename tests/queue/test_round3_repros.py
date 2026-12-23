"""Round-3 reviewer repros (adopted): each failed on e8f3f99."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory import events as ev
from factory.models import Job, ProjectRef, StageResult
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import MERGE_FAILED, TASK_MERGED, DurableWorker
from tests.fakes import FakeClock, make_config, make_services
from tests.queue.conftest import StubOrch, qjob
from tests.queue.test_mergeq import _worker_env, git, repo  # noqa: F401  (fixture)

T = "T-001-01"


# R3.1 — "a restarted stage enqueues nothing new" holds only when the re-run routes to the same role:
# the staged key is {subject}:{role}:from:{parent}. gate_code J1 approves (qa job written in the staged tx),
# the worker dies before complete(); J1 is re-leased and the agent (non-deterministic) now says
# changes_requested → a dev job is written too. T now has two live pipelines from one parent job.
def test_rerun_with_a_different_route_enqueues_nothing_new(tmp_path: Path) -> None:
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "worktrees": False, "poll_s": 0.01},
        worker={"kind": "durable"},
    )
    s = make_services(tmp_path, cfg)
    q, clock, w = s.queue, s.clock, s.worker
    assert isinstance(q, SqliteQueue) and isinstance(clock, FakeClock) and isinstance(w, DurableWorker)
    q.enqueue(qjob(id="J1", subject=T, role="gate_code"))

    def route(next_role: str, handoff: str):  # what Orchestrator._enqueue_next does
        def fn(job: Job) -> StageResult:
            j = q.enqueue(
                Job(
                    id="",
                    project="demo",
                    subject=T,
                    role=next_role,
                    idempotency_key=f"{T}:{next_role}:{handoff}",
                )
            )
            return StageResult(
                run_id="R", handoff_id=handoff, next_role=next_role, status="routed", enqueued=[j.id]
            )

        return fn

    real_complete = q.complete

    def sigkill(*a: object, **k: object) -> bool:
        raise SystemExit("SIGKILL after the staged commit, before complete()")

    object.__setattr__(q, "complete", sigkill)
    with pytest.raises(SystemExit):
        w.run_job(StubOrch(s, cfg, route("qa", "H1")), q, q.lease("w0", ["stage"], 300), "w0")  # type: ignore[arg-type]
    object.__setattr__(q, "complete", real_complete)
    clock.advance(301)  # lease expires; J1 is reaped and re-leased
    rerun = route("dev", "H2")  # J1's re-run: the gate now says changes_requested

    def dispatch(job: Job) -> StageResult:  # the qa twin runs too (here: done, nothing more to enqueue)
        return (
            rerun(job)
            if job.id == "J1"
            else StageResult(run_id="R", handoff_id="H3", next_role="pm", status="routed")
        )

    orch = StubOrch(s, cfg, dispatch)
    for _ in range(3):  # the qa twin (no backoff) runs first, then J1's re-run (the subject hold orders them)
        clock.advance(3600)  # past any retry backoff
        w.work(orch, once=True)
        j1 = q.get("J1")
        if j1 is not None and j1.state == "done":
            break
    children = sorted(j.role or "" for j in q.jobs() if (j.idempotency_key or "").endswith(":from:J1"))
    assert children == ["qa"], (
        f"parent J1 enqueued {children} across its two runs; ran: {[(r.id, r.role) for r in orch.ran]}"
    )


# R3.2 — the worker skips the merge whenever the task has a merge record, even if the task branch has new
# commits since. A second qa `done` on an already-merged task (the twin pipeline of R3.1, or a task reopened
# by a re-plan / human resume) loses its work silently: no merge, no merge.failed, no escalation.
def test_new_work_on_a_merged_task_is_merged_or_escalated(tmp_path: Path, repo: ProjectRef) -> None:  # noqa: F811
    _, orch, q = _worker_env(tmp_path, repo)
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    wt = tmp_path / "state" / "wt" / "demo" / T
    feat = tmp_path / "state" / "wt" / "demo" / "FEAT-001"

    def qa_done(name: str):
        def fn(job: Job) -> StageResult:
            (wt / name).write_text(name + "\n")  # the work of this pipeline (committed by merge_task)
            return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=[])

        return fn

    q.enqueue(qjob(id="JQ1", subject=T, role="qa"))
    orch.fn = qa_done("first.txt")
    assert w.work(orch, once=True) == 1
    assert (feat / "first.txt").exists() and q.repo.merged_tasks("demo", "FEAT-001") == {T}
    orch.events.clear()
    q.enqueue(qjob(id="JQ2", subject=T, role="qa"))
    orch.fn = qa_done("fix.txt")
    assert w.work(orch, once=True) == 1
    reported = {TASK_MERGED, MERGE_FAILED, ev.ESCALATED} & set(orch.kinds())
    assert (feat / "fix.txt").exists() or reported, (
        f"second qa done on {T}: fix.txt not merged and nothing reported (events {orch.kinds()}); "
        f"task branch ahead of feature: {git(feat, 'log', '--oneline', 'ctx/FEAT-001..ctx/' + T)!r}"
    )


# R3.3 (minor) — verify-artifact cleanup follows symlinks: an untracked link left by verify that points at a
# tracked file makes remove_files delete the tracked file (resolve() → unlink target), and the next factory
# commit_all commits that deletion to the feature branch.
def test_cleanup_never_deletes_a_symlink_target(tmp_path: Path, repo: ProjectRef) -> None:  # noqa: F811
    from factory.queue.worktrees import WorktreeManager
    from factory.system import GitCli, SubprocessProc
    from tests.queue.test_mergeq import mq

    proc = SubprocessProc()
    mgr = WorktreeManager(GitCli(proc), proc, tmp_path / "wt")
    task = mgr.ensure(repo, T)
    (task / "b.txt").write_text("b\n")

    def build(project: ProjectRef, wt: Path, b: str) -> tuple[bool, str]:
        (wt / "latest.txt").symlink_to("a.txt")  # e.g. a test/report step linking "latest" output
        return True, "ok"

    assert mq(mgr, verifier=build).merge_task(repo, T).ok
    feat = mgr.path(repo, "FEAT-001")
    assert (feat / "a.txt").exists(), (
        f"tracked a.txt deleted by cleanup; status: {git(feat, 'status', '--porcelain')!r}"
    )
