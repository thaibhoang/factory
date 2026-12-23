"""Round-2 reviewer repros (adopted): each failed on 784b5f5."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory.models import Job, ProjectRef
from factory.orchestrator import Orchestrator
from factory.queue.mergeq import MergeQueue
from factory.queue.sqlite import SqliteQueue
from factory.queue.worktrees import WorktreeManager, branch_of
from factory.runners.fake import FakeRunner
from factory.system import GitCli, LocalSandbox, SubprocessProc
from tests.fakes import FakeClock, make_config, make_services
from tests.helpers import ho

F, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"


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


# R2.1 — a worker killed during merge verify leaves the feature worktree mid-merge (MERGE_HEAD, merge staged).
# The retried qa job calls merge_task again: commit_all(feature) commits the half-done merge, `git merge`
# says "Already up to date", and the task is reported merged although verify is red (never ran to the end).
def test_merge_after_crash_mid_verify_still_verifies(tmp_path: Path, repo: ProjectRef) -> None:
    proc = SubprocessProc()
    mgr = WorktreeManager(GitCli(proc), proc, tmp_path / "wt")
    feat = mgr.ensure(repo, F)
    task = mgr.ensure(repo, T1)
    (task / "broken.go").write_text("package x\nfunc (\n")  # red code
    git(task, "add", "-A")
    git(task, "commit", "-qm", "task work")
    before = git(feat, "rev-parse", "HEAD")
    # exactly what merge_task did before the SIGKILL hit inside self._verify(...)
    git(feat, "merge", "--no-ff", "--no-commit", "-m", f"Merge {T1} into {F}", branch_of(T1))
    red = MergeQueue(GitCli(proc), proc, LocalSandbox(proc), mgr, verifier=lambda p, w, b: (False, "FAIL"))
    out = red.merge_task(repo, T1)  # the re-leased qa job's merge
    assert not out.ok, f"unverified merge reported ok: {out} (feature HEAD moved {before[:7]}→{out.sha})"


def _orch(
    tmp_path: Path, refs: list[str], cards: dict[str, dict[str, Any]]
) -> tuple[Orchestrator, SqliteQueue]:
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "merge_verify": []},
        worker={"kind": "durable"},
    )
    s = make_services(tmp_path, cfg)
    q, r = s.queue, s.runner
    assert isinstance(q, SqliteQueue) and isinstance(r, FakeRunner)
    object.__setattr__(s.context, "task_meta", lambda project, wt, task: cards.get(task, {}))
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=refs), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)  # the re-run after a crash
    orch = Orchestrator(cfg, s)
    q.enqueue(Job(id="JT", project="demo", subject=F, role="tech"))
    j = q.lease("w0", ["stage"], 300)
    assert j is not None and j.role == "tech"
    orch.run_stage(j)
    q.complete(j.id, owner="w0")
    return orch, q


def _lease_between_fanout_enqueues(orch: Orchestrator, q: SqliteQueue) -> list[Job]:
    """Run gate_plan; right after the first dev job is enqueued, another worker polls the queue."""
    got: list[Job] = []
    real = q.enqueue

    def enqueue(job: Job) -> Job:
        out = real(job)
        if job.role == "dev" and not got:
            j = q.lease("other-worker", ["stage"], 300)
            if j is not None:
                got.append(j)
        return out

    object.__setattr__(q, "enqueue", enqueue)
    gp = q.lease("w1", ["stage"], 300)
    assert gp is not None and gp.role == "gate_plan"
    orch.run_stage(gp)
    q.complete(gp.id, owner="w1")
    object.__setattr__(q, "enqueue", real)
    while (j := q.lease("third-worker", ["stage"], 300)) is not None:
        got.append(j)
    return got


# R2.2 — fan-out order race: the dev jobs of one fan-out are enqueued one by one, and each is judged only
# against the tasks enqueued so far. Two undeclared tasks (must run alone) listed as [T2, T1] by tech:
# a worker polling between the two enqueues leases T2; T1 is then batch 0 and is leased too → both run.
def test_undeclared_tasks_never_run_together(tmp_path: Path) -> None:
    orch, q = _orch(tmp_path, refs=[T2, T1], cards={})
    leased = [j.subject for j in _lease_between_fanout_enqueues(orch, q)]
    assert sorted(leased) != [T1, T2], f"undeclared tasks leased concurrently: {leased}"


# R2.2b — same race with `after`: T1 after T2, enqueued T1 first → T1 leased before T2 even exists.
def test_after_dependency_holds_across_fanout_enqueues(tmp_path: Path) -> None:
    cards = {T1: {"code": ["one.go"], "after": [T2]}, T2: {"code": ["two.go"]}}
    orch, q = _orch(tmp_path, refs=[T1, T2], cards=cards)
    leased = [j.subject for j in _lease_between_fanout_enqueues(orch, q)]
    assert T1 not in leased, f"T1 leased although its dependency T2 is not merged: {leased}"


# R2.3 — duplicate fan-out after a restart: the gate_plan worker dies after run_stage enqueued the dev jobs
# but before complete(). The lease expires, gate_plan runs again (new handoff → new idempotency keys), so
# every task gets a second dev job, and nothing stops two workers from running both in the same worktree.
def test_restarted_fanout_does_not_run_a_task_twice_concurrently(tmp_path: Path) -> None:
    orch, q = _orch(tmp_path, refs=[T1, T2], cards={T1: {"code": ["one.go"]}, T2: {"code": ["two.go"]}})
    clock = orch.s.clock
    assert isinstance(clock, FakeClock)
    gp = q.lease("w1", ["stage"], 300)
    assert gp is not None and gp.role == "gate_plan"
    orch.run_stage(gp)  # fan-out enqueued … then SIGKILL before complete()
    clock.advance(301)
    leased: list[str] = []  # workers poll; nobody completes a dev job during this test
    n = 0
    while (j := q.lease(f"w{n}", ["stage"], 300)) is not None:
        n += 1
        if j.id == gp.id:  # reaped → the same gate_plan job runs again
            orch.run_stage(j)
            q.complete(j.id, owner=f"w{n - 1}")
        else:
            leased.append(j.subject)
    assert len(leased) == len(set(leased)), f"same task leased twice at once (one worktree): {leased}"
