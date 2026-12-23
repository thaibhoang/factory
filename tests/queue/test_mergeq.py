"""Worktree manager and merge queue on real git repos in tmp dirs."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from factory import events as ev
from factory.config import FactoryConfig
from factory.models import ExecResult, Job, ProjectRef, StageResult
from factory.queue.mergeq import MergeQueue
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import MERGE_FAILED, TASK_MERGED, DurableWorker
from factory.queue.worktrees import WorktreeManager
from factory.system import GitCli, LocalSandbox, SubprocessProc
from tests.fakes import make_config, make_services
from tests.queue.conftest import StubOrch, qjob


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> ProjectRef:
    r = tmp_path / "repo"
    r.mkdir(exist_ok=True)
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("one\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return ProjectRef(name="demo", repo_path=r, base_branch="main")


@pytest.fixture
def mgr(tmp_path: Path) -> WorktreeManager:
    proc = SubprocessProc()
    return WorktreeManager(GitCli(proc), proc, tmp_path / "wt")


def mq(mgr: WorktreeManager, verifier: object = None, fallback: list[str] | None = None) -> MergeQueue:
    proc = SubprocessProc()
    return MergeQueue(
        GitCli(proc),
        proc,
        LocalSandbox(proc),
        mgr,
        verifier=verifier,  # type: ignore[arg-type]
        fallback_verify=fallback,
    )


def test_worktrees_feature_then_task(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    feat = mgr.path(repo, "FEAT-001")
    assert git(feat, "rev-parse", "--abbrev-ref", "HEAD") == "ctx/FEAT-001"
    assert git(task, "rev-parse", "--abbrev-ref", "HEAD") == "ctx/T-001-01"
    assert mgr.ensure(repo, "T-001-01") == task  # idempotent
    mgr.remove(repo, "T-001-01")
    assert not task.exists()
    assert mgr.ensure(repo, "T-001-01") == task  # branch kept: attached again
    with pytest.raises(ValueError):
        mgr.path(repo, "../etc")


def test_clean_merge(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    (task / "b.txt").write_text("new\n")  # uncommitted agent work: committed by the merge queue
    out = mq(mgr).merge_task(repo, "T-001-01")
    feat = mgr.path(repo, "FEAT-001")
    assert out.ok and out.sha == git(feat, "rev-parse", "HEAD")
    assert (feat / "b.txt").read_text() == "new\n"
    assert len(git(feat, "rev-list", "--parents", "-n1", "HEAD").split()) == 3  # --no-ff merge commit


def test_conflict_aborts(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    feat = mgr.path(repo, "FEAT-001")
    (feat / "a.txt").write_text("feature\n")
    git(feat, "commit", "-qam", "feature change")
    before = git(feat, "rev-parse", "HEAD")
    (task / "a.txt").write_text("task\n")
    out = mq(mgr).merge_task(repo, "T-001-01")
    assert not out.ok and out.reason == "conflict"
    assert git(feat, "rev-parse", "HEAD") == before and git(feat, "status", "--porcelain") == ""
    no_merge = subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=feat, check=False)
    assert no_merge.returncode != 0


def test_red_verify_aborts(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    (task / "b.txt").write_text("x\n")
    before = git(mgr.ensure(repo, "FEAT-001"), "rev-parse", "HEAD")
    calls = []

    def red(project: ProjectRef, wt: Path, base: str) -> tuple[bool, str]:
        calls.append((wt, base))
        return False, "go test: FAIL"

    out = mq(mgr, verifier=red).merge_task(repo, "T-001-01")
    feat = mgr.path(repo, "FEAT-001")
    assert not out.ok and out.reason == "verify" and "FAIL" in out.detail
    assert calls == [(feat, before)] and git(feat, "rev-parse", "HEAD") == before
    assert not (feat / "b.txt").exists()


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
def test_fallback_make_verify(repo: ProjectRef, mgr: WorktreeManager) -> None:
    feat = mgr.ensure(repo, "FEAT-001")
    (feat / "Makefile").write_text("verify:\n\ttest -f ok.txt\n")
    git(feat, "add", "-A")
    git(feat, "commit", "-qm", "makefile")
    t1 = mgr.ensure(repo, "T-001-01")
    (t1 / "x.txt").write_text("x\n")
    assert mq(mgr).merge_task(repo, "T-001-01").reason == "verify"
    t2 = mgr.ensure(repo, "T-001-02")
    (t2 / "ok.txt").write_text("ok\n")
    assert mq(mgr).merge_task(repo, "T-001-02").ok


def _worker_env(tmp_path: Path, repo: ProjectRef) -> tuple[FactoryConfig, StubOrch, SqliteQueue]:
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        projects={"demo": {"repo_path": str(repo.repo_path)}},
        queue={"kind": "sqlite", "poll_s": 0.01, "merge_verify": []},
        worker={"kind": "durable"},
    )
    proc = SubprocessProc()
    s = make_services(tmp_path, cfg, proc=proc, git=GitCli(proc))
    assert isinstance(s.queue, SqliteQueue)
    return (
        cfg,
        StubOrch(
            s,
            cfg,
            lambda j: StageResult(
                run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=["JOIN"]
            ),
        ),
        s.queue,
    )


def test_worker_places_task_in_worktree_and_merges_on_qa_done(tmp_path: Path, repo: ProjectRef) -> None:
    _, orch, q = _worker_env(tmp_path, repo)
    q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm"))
    q.enqueue(qjob(id="JQ", subject="T-001-01", role="qa", priority=1, payload={"worktree": "/elsewhere"}))
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    wt = tmp_path / "state" / "wt" / "demo" / "T-001-01"

    def qa_done(job: object) -> StageResult:
        assert job.payload["worktree"] == str(wt) and job.payload["base"]  # type: ignore[attr-defined]
        (wt / "c.txt").write_text("c\n")
        return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=["JOIN"])

    orch.fn = qa_done
    assert w.work(orch, once=True) == 1
    assert TASK_MERGED in orch.kinds() and not wt.exists()
    assert q.repo.merged_tasks("demo", "FEAT-001") == {"T-001-01"}
    assert (tmp_path / "state" / "wt" / "demo" / "FEAT-001" / "c.txt").exists()
    assert q.get("JOIN").state == "queued" and q.hold_reason(q.get("JOIN")) is None  # type: ignore[arg-type,union-attr]


def test_worker_merge_failure_cancels_join(tmp_path: Path, repo: ProjectRef) -> None:
    _, orch, q = _worker_env(tmp_path, repo)
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    mgr = WorktreeManager(orch.s.git, orch.s.proc, tmp_path / "state" / "wt")
    feat = mgr.ensure(repo, "FEAT-001")
    task = mgr.ensure(repo, "T-001-01")
    (feat / "a.txt").write_text("feature\n")
    git(feat, "commit", "-qam", "f")
    (task / "a.txt").write_text("task\n")
    q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm"))
    q.enqueue(qjob(id="JQ", subject="T-001-01", role="qa", priority=1))
    assert w.work(orch, once=True) == 1
    failed = [d for k, d in orch.events if k == MERGE_FAILED]
    assert failed and failed[0]["reason"] == "conflict" and failed[0]["route"] == "human"
    esc = [d for k, d in orch.events if k == ev.ESCALATED]
    assert esc and esc[0]["cause"] == "merge" and esc[0]["subject"] == "T-001-01"
    join = q.get("JOIN")
    assert join and join.state == "queued" and "T-001-01" in (q.hold_reason(join) or "")
    assert q.lease("w", ["stage"], 60) is None  # the join is held until the task is merged
    tip = git(
        repo.repo_path, "rev-parse", "ctx/T-001-01"
    )  # `queue mark-merged` records the current task head
    q.repo.record_merge("demo", "FEAT-001", "T-001-01", "manual", orch.s.clock.now(), task_head=tip)
    assert q.lease("w", ["stage"], 60) is not None
    assert q.get("JQ").state == "done" and task.exists()  # type: ignore[union-attr]
    assert (feat / "a.txt").read_text() == "feature\n"


def test_feature_stage_output_is_committed_and_tasks_fork_from_it(tmp_path: Path, repo: ProjectRef) -> None:
    _, orch, q = _worker_env(tmp_path, repo)
    feat_wt = tmp_path / "state" / "wt" / "demo" / "FEAT-001"

    def tech(job: object) -> StageResult:
        (feat_wt / "PLAN.md").write_text("plan\n")  # the agent writes the plan, does not commit
        return StageResult(run_id="R", handoff_id="H", next_role="gate_plan", status="routed")

    orch.fn = tech
    q.enqueue(qjob(id="JT", subject="FEAT-001", role="tech", payload={"base": "stale"}))
    w = orch.s.worker
    assert isinstance(w, DurableWorker) and w.work(orch, once=True) == 1
    assert "base" not in orch.ran[0].payload  # a base carried from elsewhere is dropped for a feature
    assert git(feat_wt, "status", "--porcelain") == "" and "tech output" in git(
        feat_wt, "log", "-1", "--format=%s"
    )
    mgr = WorktreeManager(orch.s.git, orch.s.proc, tmp_path / "state" / "wt")
    with mgr.lock(repo, "FEAT-001"):
        task = mgr.ensure(repo, "T-001-01")
    assert (task / "PLAN.md").read_text() == "plan\n"


def test_uncommittable_tree_fails_closed(repo: ProjectRef, mgr: WorktreeManager) -> None:
    hook = repo.repo_path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ntest ! -e nocommit\n")
    hook.chmod(0o755)
    with mgr.lock(repo, "FEAT-001"):
        task = mgr.ensure(repo, "T-001-01")
    (task / "nocommit").write_text("x\n")
    feat = mgr.path(repo, "FEAT-001")
    before = git(feat, "rev-parse", "HEAD")
    out = mq(mgr).merge_task(repo, "T-001-01")
    assert not out.ok and out.reason == "dirty"
    assert git(feat, "rev-parse", "HEAD") == before and (task / "nocommit").exists()


def test_merge_argv_and_abort_through_ports(tmp_path: Path) -> None:
    from tests.fakes import FakeGit, FakeProc

    project = ProjectRef(name="demo", repo_path=tmp_path / "repo")
    merging: list[bool] = [False]

    class Git(FakeGit):
        def merge_abort(self, cwd: Path) -> None:
            super().merge_abort(cwd)
            merging[0] = False

    def merge(argv: list[str]) -> ExecResult:
        merging[0] = True
        return ExecResult(cmd=argv, exit_code=0)

    def merge_head(argv: list[str]) -> ExecResult:
        return ExecResult(cmd=argv, exit_code=0 if merging[0] else 1)

    def commit(argv: list[str]) -> ExecResult:
        merging[0] = False
        return ExecResult(cmd=argv, exit_code=0)

    fgit, fproc = Git(), FakeProc()
    fproc.on(["git", "merge", "--no-ff"], merge).on(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], merge_head
    )
    fproc.on(["git", "commit"], commit)
    m = MergeQueue(fgit, fproc, LocalSandbox(fproc), WorktreeManager(fgit, fproc, tmp_path / "wt"))
    assert m.merge_task(project, "T-001-01").ok
    feat = tmp_path / "wt" / "demo" / "FEAT-001"
    merge = [c for c in fproc.calls if c["argv"][:2] == ["git", "merge"]]
    argv = ["git", "merge", "--no-ff", "--no-commit", "-m", "Merge T-001-01 into FEAT-001", "ctx/T-001-01"]
    assert merge == [{"argv": argv, "cwd": feat, "env": None, "timeout_s": 120, "stdin": None}]
    assert fgit.aborts == []

    def conflict(argv: list[str]) -> ExecResult:
        merging[0] = True
        return ExecResult(cmd=argv, exit_code=1, stderr="CONFLICT (content)")

    fproc.on(["git", "merge", "--no-ff"], conflict)
    out = m.merge_task(project, "T-001-01")
    assert not out.ok and out.reason == "conflict" and fgit.aborts == [feat]  # Git.merge_abort, never reset
    assert not [c for c in fproc.calls if "reset" in c["argv"] or "clean" in c["argv"]]


def test_crash_after_merge_commit_reverifies_without_reverting(
    repo: ProjectRef, mgr: WorktreeManager
) -> None:
    """Merge commit present, no verify record (crash before record_merge): verify that commit again."""
    task = mgr.ensure(repo, "T-001-01")
    (task / "b.txt").write_text("b\n")
    git(task, "add", "-A")
    git(task, "commit", "-qm", "task")
    feat = mgr.path(repo, "FEAT-001")
    base = git(feat, "rev-parse", "HEAD")
    git(feat, "merge", "--no-ff", "-m", "Merge T-001-01 into FEAT-001", "ctx/T-001-01")  # then: SIGKILL
    merged = git(feat, "rev-parse", "HEAD")
    seen: list[str] = []

    def red(project: ProjectRef, wt: Path, b: str) -> tuple[bool, str]:
        seen.append(b)
        return False, "FAIL"

    out = mq(mgr, verifier=red).merge_task(repo, "T-001-01")
    assert not out.ok and out.reason == "verify" and seen == [base]  # base = the merge's first parent
    assert git(feat, "rev-parse", "HEAD") == merged  # never reverted silently: a human decides
    ok = mq(mgr, verifier=lambda p, w, b: (True, "ok")).merge_task(repo, "T-001-01")
    assert ok.ok and ok.sha == merged


def test_verify_artifacts_do_not_reach_the_feature_branch(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    (task / "b.txt").write_text("b\n")

    def build(project: ProjectRef, wt: Path, b: str) -> tuple[bool, str]:
        (wt / "out").mkdir()
        (wt / "out" / "report.xml").write_text("<x/>")
        return True, "ok"

    assert mq(mgr, verifier=build).merge_task(repo, "T-001-01").ok
    feat = mgr.path(repo, "FEAT-001")
    assert not (feat / "out").exists() and git(feat, "status", "--porcelain") == ""


def test_merged_task_cleanup_failure_is_not_a_merge_failure(
    tmp_path: Path, repo: ProjectRef, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, orch, q = _worker_env(tmp_path, repo)

    def stuck(self: WorktreeManager, project: ProjectRef, subject: str) -> None:
        raise RuntimeError("worktree locked")

    monkeypatch.setattr(WorktreeManager, "remove", stuck)
    q.enqueue(qjob(id="JQ", subject="T-001-01", role="qa"))
    w = orch.s.worker
    assert isinstance(w, DurableWorker) and w.work(orch, once=True) == 1
    assert (
        TASK_MERGED in orch.kinds() and MERGE_FAILED not in orch.kinds() and ev.ESCALATED not in orch.kinds()
    )


def test_verify_rewrites_of_tracked_files_are_undone(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    (task / "b.txt").write_text("b\n")

    def fmt(project: ProjectRef, wt: Path, b: str) -> tuple[bool, str]:
        (wt / "a.txt").write_text("reformatted\n")  # e.g. a formatter with -w
        (wt / "b.txt").write_text("rewritten\n")
        return True, "ok"

    assert mq(mgr, verifier=fmt).merge_task(repo, "T-001-01").ok
    feat = mgr.path(repo, "FEAT-001")
    assert git(feat, "status", "--porcelain") == ""
    assert (feat / "a.txt").read_text() == "one\n" and (feat / "b.txt").read_text() == "b\n"


def test_cleanup_removes_links_not_targets_and_keeps_dirs(tmp_path: Path) -> None:
    wt = tmp_path / "w"
    (wt / "d").mkdir(parents=True)
    (wt / "a.txt").write_text("a")
    (wt / "d" / "keep").write_text("k")
    (wt / "out").mkdir()
    (wt / "out" / "x").write_text("x")
    (wt / "link").symlink_to("a.txt")
    (wt / "dlink").symlink_to("d")
    outside = tmp_path / "secret"
    outside.write_text("s")
    WorktreeManager.remove_files(wt, ["dlink/keep", "link", "dlink", "out/x", "../secret", "d"])
    assert (wt / "a.txt").exists() and (wt / "d" / "keep").exists() and outside.exists()
    assert not (wt / "link").is_symlink() and not (wt / "dlink").is_symlink() and not (wt / "out").exists()


def test_recorded_task_without_new_work_is_already_merged(tmp_path: Path, repo: ProjectRef) -> None:
    """qa re-run after a crash between record_merge and complete(): nothing is verified or reported again."""
    _, orch, q = _worker_env(tmp_path, repo)
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    q.enqueue(qjob(id="JQ1", subject="T-001-01", role="qa"))
    assert w.work(orch, once=True) == 1
    sha = q.repo.merge_sha("demo", "T-001-01")
    assert sha is not None and orch.kinds().count(TASK_MERGED) == 1
    calls: list[str] = []

    def spy(project: ProjectRef, wt: Path, b: str) -> tuple[bool, str]:
        calls.append(b)
        return True, "ok"

    feat = tmp_path / "state" / "wt" / "demo" / "FEAT-001"
    proc = SubprocessProc()
    m = MergeQueue(
        GitCli(proc), proc, LocalSandbox(proc), WorktreeManager(GitCli(proc), proc, feat.parent.parent)
    )
    m.verifier = spy
    out = m.merge_task(repo, "T-001-01", recorded=q.repo.merge_record("demo", "T-001-01"))
    assert out.ok and out.already and out.sha == sha and calls == []
    q.enqueue(qjob(id="JQ2", subject="T-001-01", role="qa"))  # the worker path: no second task.merged
    orch.events.clear()
    assert w.work(orch, once=True) == 1
    assert TASK_MERGED not in orch.kinds() and q.repo.merge_sha("demo", "T-001-01") == sha


def test_plugin_task_head_reads_git_and_sees_uncommitted_work(tmp_path: Path, repo: ProjectRef) -> None:
    _, orch, q = _worker_env(tmp_path, repo)
    assert q.task_heads is not None

    def head() -> str | None:
        assert q.task_heads is not None
        return q.task_heads("demo", "FEAT-001", {"T-001-01"}).get("T-001-01")

    assert head() is None  # no branch yet
    mgr = WorktreeManager(orch.s.git, orch.s.proc, tmp_path / "state" / "wt")
    with mgr.lock(repo, "FEAT-001"):
        task = mgr.ensure(repo, "T-001-01")
    tip = git(task, "rev-parse", "HEAD")
    assert head() == tip
    (task / "new.txt").write_text("n\n")
    assert head() is None  # uncommitted new work: no record can cover it
    assert q.task_heads("demo", "FEAT-001", set())["T-001-01"] == tip  # not checked: the branch head
    git(task, "add", "-A")
    git(task, "commit", "-qm", "gen 2")
    assert head() not in (None, tip)


def test_cancelled_job_commits_merges_and_enqueues_nothing(tmp_path: Path, repo: ProjectRef) -> None:
    """Fencing: a job cancelled while its agent runs leaves no commit, no merge and no enqueued job."""
    _, orch, q = _worker_env(tmp_path, repo)
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    wt = tmp_path / "state" / "wt" / "demo" / "T-001-01"
    feat = tmp_path / "state" / "wt" / "demo" / "FEAT-001"

    def cancelled_mid_run(job: Job) -> StageResult:
        (wt / "zombie.txt").write_text("z\n")
        nxt = q.enqueue(Job(id="", project="demo", subject="FEAT-001", role="pm", idempotency_key="k"))
        assert q.cancel(job.id)  # `factory queue cancel` while the agent runs
        return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=[nxt.id])

    orch.fn = cancelled_mid_run
    q.enqueue(qjob(id="JQ", subject="T-001-01", role="qa"))
    assert w.work(orch, once=True) == 1
    tip = git(wt, "rev-parse", "HEAD")
    assert "zombie.txt" in git(wt, "status", "--porcelain")  # not committed onto the task branch
    assert git(repo.repo_path, "rev-parse", "ctx/T-001-01") == tip
    assert not (feat / "zombie.txt").exists() and q.repo.merge_record("demo", "T-001-01") is None
    assert [j.id for j in q.jobs()] == ["JQ"]  # the staged pm job was discarded
    assert [e.data["parent"] for e in orch.s.store.events.list(kind="job.enqueue_discarded")] == ["JQ"]
    assert "job.lease_lost" in orch.kinds()
    assert TASK_MERGED not in orch.kinds() and MERGE_FAILED not in orch.kinds()


def test_merge_is_fenced_before_its_commit(repo: ProjectRef, mgr: WorktreeManager) -> None:
    task = mgr.ensure(repo, "T-001-01")
    (task / "b.txt").write_text("b\n")
    feat = mgr.path(repo, "FEAT-001")
    before = git(feat, "rev-parse", "HEAD")
    lease = [True]

    def verify_then_lose_lease(project: ProjectRef, wt: Path, b: str) -> tuple[bool, str]:
        lease[0] = False  # the lease expires during a long verify
        return True, "ok"

    out = mq(mgr, verifier=verify_then_lose_lease).merge_task(repo, "T-001-01", fence=lambda: lease[0])
    assert not out.ok and out.reason == "fenced"
    assert git(feat, "rev-parse", "HEAD") == before and git(feat, "status", "--porcelain") == ""
    no_merge = subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=feat, check=False)
    assert no_merge.returncode != 0
