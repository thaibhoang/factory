"""Round-7 reviewer repros (adopted, real git): each failed on 748b99b."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from factory.models import ExecResult, ProjectRef
from factory.queue import make_task_heads
from factory.queue.sqlite import SqliteQueue
from factory.system import GitCli, SubprocessProc
from tests.fakes import make_config, make_services
from tests.queue.conftest import qjob
from tests.queue.test_mergeq import git, repo  # noqa: F401  (fixture)

T1 = "T-001-01"


def _setup(tmp_path: Path, repo: ProjectRef) -> tuple[Any, SqliteQueue, Path, str]:  # noqa: F811
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        projects={"demo": {"repo_path": str(repo.repo_path)}},
        queue={"kind": "sqlite", "max_concurrent": None, "merge_verify": []},
        worker={"kind": "durable"},
    )
    proc = SubprocessProc()
    s = make_services(tmp_path, cfg, proc=proc, git=GitCli(proc))  # real git, as in test_heads.py
    q = s.queue
    assert isinstance(q, SqliteQueue) and q.task_heads is not None
    root = cfg.state_dir / "wt"
    wt = root / "demo" / T1
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo.repo_path, "worktree", "add", "-q", "-b", f"ctx/{T1}", str(wt), "main")
    gen1 = git(wt, "rev-parse", "HEAD")
    q.repo.record_merge("demo", "FEAT-001", T1, "m1", s.clock.now(), task_head=gen1)  # generation 1 merged
    q.enqueue(qjob(id="D1", subject=T1, role="dev"))  # reopened: generation 2
    assert q.lease("w0", ["stage"], 300) is not None
    (wt / "gen2.txt").write_text("generation 2 work\n")  # the agent's work, not committed yet
    q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm"))
    assert q.lease("w1", ["stage"], 300) is None  # control: D1 live → join held
    return cfg, q, root, gen1


def test_r7_1_completion_timestamp_before_read_at_skips_the_dirty_check(
    tmp_path: Path,
    repo: ProjectRef,  # noqa: F811
) -> None:
    """D1 (reopened task, generation 2) crashes on its last attempt: no `_commit`, the work stays
    uncommitted, `fail()` settles it `dead` (no follow-up job on T1). `fail()` reads the clock (t_c) BEFORE
    `db.tx()`, so its write can land after another thread's `_snapshot` has read read_at > t_c and seen D1
    leased (T1 is therefore not dirty-checked). In the lease transaction T1 is not live (updated_at = t_c <
    read_at) and the snapshot head equals the record → merged. Same with `complete()` after a failed
    `_commit` on an escalating stage (`settle(..., self.clock.now())` is evaluated before the lock)."""
    _cfg, q, _root, _gen1 = _setup(tmp_path, repo)
    t_c = q.clock.now()  # fail()'s `now`, read before its db.tx() gets the write lock
    inner = q.task_heads
    assert inner is not None

    def task_heads(project: str, feature: str, check: set[str]) -> dict[str, str | None]:
        assert T1 not in check  # D1 was leased at the snapshot's live query
        assert q.repo.settle("D1", "w0", "dead", t_c, error="crash")  # the delayed write lands now
        return inner(project, feature, check)

    q.task_heads = task_heads
    got = q.lease("w1", ["stage"], 300)
    # rule: T1's worktree holds uncommitted work → unmerged → the join must stay held
    assert got is None, f"join {got and got.id} leased while {T1} has uncommitted work"


def test_r7_2_commit_after_lease_loss_between_ref_read_and_status(
    tmp_path: Path,
    repo: ProjectRef,  # noqa: F811
) -> None:
    """D1 is cancelled (`factory queue cancel`) while its agent runs; the worker still `_commit`s at the end
    of run_stage (worker.py `_run_stage` ignores `lost`). If that commit lands between the snapshot's
    `for-each-ref` (reads gen1) and its `status --porcelain` (now clean), T1 looks merged at gen1."""
    cfg, q, root, gen1 = _setup(tmp_path, repo)
    assert q.cancel("D1")
    wt = root / "demo" / T1

    class ZombieCommit(SubprocessProc):
        def run(self, argv: list[str], **kw: Any) -> ExecResult:  # type: ignore[override]
            r = super().run(argv, **kw)
            if "for-each-ref" in argv:  # the zombie worker's commit_all lands right after the ref read
                subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
                subprocess.run(["git", "commit", "-qm", "gen2"], cwd=wt, check=True)
            return r

    q.task_heads = make_task_heads(cfg, ZombieCommit(), root)
    got = q.lease("w1", ["stage"], 300)
    head = git(wt, "rev-parse", "HEAD")
    assert head != gen1  # at the transaction the branch is at gen2, the record covers gen1
    assert got is None, f"join {got and got.id} leased; {T1} head {head[:8]} != recorded {gen1[:8]}"
