"""Round-1 reviewer repros (adopted): each failed on 1c4e4f7."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from factory.models import Job, ProjectRef, StageResult
from factory.queue.mergeq import MergeQueue
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import DurableWorker
from factory.queue.worktrees import WorktreeManager
from factory.sandbox.docker import SandboxError, _mount
from factory.system import GitCli, LocalSandbox, SubprocessProc
from tests.fakes import FakeClock, make_config, make_services
from tests.queue.conftest import StubOrch, make_queue, qjob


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


def _env(tmp_path: Path, repo: ProjectRef, workers: int) -> tuple[StubOrch, SqliteQueue]:
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        projects={"demo": {"repo_path": str(repo.repo_path)}},
        queue={"kind": "sqlite", "poll_s": 0.01, "merge_verify": [], "workers": workers},
        worker={"kind": "durable"},
    )
    proc = SubprocessProc()
    s = make_services(tmp_path, cfg, proc=proc, git=GitCli(proc))
    assert isinstance(s.queue, SqliteQueue)
    return StubOrch(s, cfg, lambda j: None), s.queue  # type: ignore[arg-type,return-value]


# F1.1 — the pm join (enqueued by run_stage of the last qa) is leasable before the task is merged.
def test_join_does_not_run_before_last_task_is_merged(tmp_path: Path, repo: ProjectRef) -> None:
    orch, q = _env(tmp_path, repo, workers=2)
    wt_root = tmp_path / "state" / "wt" / "demo"
    seen: dict[str, bool] = {}

    def stage(job: Job) -> StageResult:
        if job.role == "qa":  # like Orchestrator._enqueue_next: last task done → pm join on the feature
            (wt_root / "T-001-01" / "c.txt").write_text("c\n")
            j = q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm", idempotency_key="FEAT-001:pm:x"))
            time.sleep(0.3)  # rest of run_stage (events, return); any delay opens the window
            return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=[j.id])
        seen["merged_when_pm_ran"] = (wt_root / "FEAT-001" / "c.txt").exists()
        return StageResult(run_id="R", handoff_id="H2", next_role="human", status="escalated")

    orch.fn = stage
    q.enqueue(qjob(id="JQ", subject="T-001-01", role="qa"))
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    t = threading.Thread(target=w.work, args=(orch,), kwargs={"max_jobs": 2})
    t.start()
    t.join(20)
    assert seen, "pm join never ran"
    assert seen["merged_when_pm_ran"], "pm join ran on the feature before the last task was merged"


# F1.2 — an exception in the merge step retries the whole qa stage (a new LLM run) and leaves the join queued.
def test_merge_exception_does_not_rerun_stage_or_leave_join(
    tmp_path: Path, repo: ProjectRef, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch, q = _env(tmp_path, repo, workers=1)

    def stage(job: Job) -> StageResult:
        j = q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm", idempotency_key="FEAT-001:pm:x"))
        return StageResult(run_id="R", handoff_id="H", next_role="pm", status="routed", enqueued=[j.id])

    def boom(self: MergeQueue, project: ProjectRef, task: str) -> object:
        raise RuntimeError("git commit failed: index.lock exists")

    orch.fn = stage
    monkeypatch.setattr(MergeQueue, "merge_task", boom)
    q.enqueue(qjob(id="JQ", subject="T-001-01", role="qa", priority=1))
    w = orch.s.worker
    assert isinstance(w, DurableWorker)
    w.work(orch, once=True)
    jq, join = q.get("JQ"), q.get("JOIN")
    assert jq and join
    assert jq.state != "queued", "qa stage queued again: agent re-runs because the merge step raised"
    # adapted: the join stays queued but is held by the queue (F1.1 gate) instead of being cancelled
    assert q.hold_reason(join) is not None, "pm join left runnable although the task was never merged"
    assert q.lease("w", ["stage"], 60) is None


# F1.3 — merge failure on a feature worktree with uncommitted work wipes that work (`reset --hard`).
def test_failed_merge_keeps_uncommitted_feature_work(tmp_path: Path, repo: ProjectRef) -> None:
    proc = SubprocessProc()
    mgr = WorktreeManager(GitCli(proc), proc, tmp_path / "wt")
    feat = mgr.ensure(repo, "FEAT-001")
    task = mgr.ensure(repo, "T-001-01")
    (feat / "a.txt").write_text("plan written by tech, not committed\n")  # feature-stage output
    (task / "b.txt").write_text("task\n")
    mq = MergeQueue(GitCli(proc), proc, LocalSandbox(proc), mgr, verifier=lambda p, w, b: (False, "red"))
    out = mq.merge_task(repo, "T-001-01")
    assert not out.ok
    assert (feat / "a.txt").read_text() == "plan written by tech, not committed\n", "feature work lost"


# F1.4 — a task job inheriting a `base` from another subject kept it (wave 2 diffed against a stale fork).
def test_task_base_is_its_own_fork_point(tmp_path: Path, repo: ProjectRef) -> None:
    proc = SubprocessProc()
    mgr = WorktreeManager(GitCli(proc), proc, tmp_path / "wt")
    feat = mgr.ensure(repo, "FEAT-001")
    stale = git(feat, "rev-parse", "HEAD")  # e.g. carried from wave-1 qa → pm join → gate_plan → dev
    (feat / "z.txt").write_text("wave-1 merge\n")
    git(feat, "add", "-A")
    git(feat, "commit", "-qm", "wave 1 merged")
    job = qjob(subject="T-001-05", role="dev", payload={"base": stale, "worktree": str(feat)})
    placed = DurableWorker._place(mgr, repo, job)
    assert placed.payload["base"] == git(feat, "rev-parse", "HEAD"), "task base is not its fork point"


# F1.6 — SCAN=200: blocked candidates ahead of an admissible job starve it.
def test_admissible_job_behind_200_blocked_ones_is_leased(tmp_path: Path) -> None:
    q = make_queue(tmp_path, FakeClock(), max_concurrent=None, max_per_project=1)
    q.enqueue(qjob(id="A000", subject="FEAT-900", project="a", priority=5))
    assert q.lease("w", ["stage"], 60) is not None  # project a at its limit now
    for i in range(1, 260):
        q.enqueue(qjob(id=f"A{i:03d}", subject=f"FEAT-{i:03d}", project="a", priority=5))
    q.enqueue(qjob(id="B000", subject="FEAT-001", project="b"))
    j = q.lease("w", ["stage"], 60)
    assert j is not None and j.id == "B000", "project b starved by project a's blocked backlog"


# F1.7 — an enqueue whose id exists under another key crashes instead of returning/raising cleanly.
def test_enqueue_id_collision_is_handled(tmp_path: Path) -> None:
    q = make_queue(tmp_path)
    q.enqueue(qjob(id="J1", idempotency_key="a"))
    try:
        j = q.enqueue(qjob(id="J1", idempotency_key="b"))
    except TypeError as e:  # _job(None)
        pytest.fail(f"crash on id collision: {e!r}")
    assert j is not None


# F1.8 — mount check is a substring denylist: host root and /var/run (docker.sock's dir) pass.
@pytest.mark.parametrize("m", ["/:/host", "/var/run:/r", "/run:/r", "/srv/x/../../run:/r"])
def test_dangerous_mounts_rejected(m: str) -> None:
    with pytest.raises(SandboxError):
        _mount(m)
