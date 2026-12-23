"""Worktree manager and merge queue on real git repos in tmp dirs."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from factory.config import FactoryConfig
from factory.models import ProjectRef, StageResult
from factory.queue.mergeq import MergeQueue
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import MERGE_DONE, MERGE_FAILED, DurableWorker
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
    assert MERGE_DONE in orch.kinds() and not wt.exists()
    assert q.repo.merged_tasks("demo", "FEAT-001") == {"T-001-01"}
    assert (tmp_path / "state" / "wt" / "demo" / "FEAT-001" / "c.txt").exists()
    assert q.get("JOIN").state == "queued"  # type: ignore[union-attr]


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
    assert failed[0]["cancelled"] == ["JOIN"] and q.get("JOIN").state == "cancelled"  # type: ignore[union-attr]
    assert q.get("JQ").state == "done" and task.exists()  # type: ignore[union-attr]
