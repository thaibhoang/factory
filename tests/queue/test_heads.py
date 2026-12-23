"""Task heads are read before the lease transaction (git never runs inside it) in one call per feature."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

from factory.models import ExecResult, ProjectRef
from factory.queue.sqlite import SqliteQueue
from factory.system import GitCli, SubprocessProc
from tests.fakes import FakeClock, make_config, make_services
from tests.queue.conftest import make_queue, qjob
from tests.queue.test_mergeq import git, repo  # noqa: F401  (fixture)


class CountingProc(SubprocessProc):
    """Real git, counted; fails the test if a subprocess runs while the queue DB is in a transaction."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.queue: SqliteQueue | None = None

    def run(self, argv: list[str], **kw: Any) -> ExecResult:  # type: ignore[override]
        assert self.queue is None or not self.queue.repo.db.conn.in_transaction, f"{argv[:3]} inside a tx"
        self.calls += 1
        return super().run(argv, **kw)


def test_lease_with_50_tasks_costs_at_most_two_git_calls(tmp_path: Path, repo: ProjectRef) -> None:  # noqa: F811
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        projects={"demo": {"repo_path": str(repo.repo_path)}},
        queue={"kind": "sqlite", "max_concurrent": None, "merge_verify": []},
        worker={"kind": "durable"},
    )
    proc = CountingProc()
    s = make_services(tmp_path, cfg, proc=proc, git=GitCli(proc))
    q = s.queue
    assert isinstance(q, SqliteQueue) and q.task_heads is not None
    proc.queue = q
    tip = git(repo.repo_path, "rev-parse", "HEAD")
    for i in range(1, 31):  # wave 1: 30 tasks merged and recorded (worktrees removed, branches kept)
        t = f"T-001-{i:02d}"
        subprocess.run(["git", "branch", "-f", f"ctx/{t}", "main"], cwd=repo.repo_path, check=True)
        q.repo.record_merge("demo", "FEAT-001", t, "sha", s.clock.now(), task_head=tip)
    q.enqueue(qjob(id="R50", subject="T-001-50", role="dev", payload={"files": ["api/**"]}))
    assert (j := q.lease("w0", ["stage"], 300)) is not None and j.id == "R50"
    for k in range(20):  # wave 2: 20 tasks held behind the running one
        q.enqueue(qjob(id=f"H{k:02d}", subject=f"T-001-{51 + k}", role="dev", payload={"files": ["api/**"]}))
    q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm"))
    for _ in range(3):
        before, t0 = proc.calls, time.monotonic()
        assert q.lease("w1", ["stage"], 300) is None  # everything held
        assert time.monotonic() - t0 < 0.5 and proc.calls - before <= 2
    st = q.status()
    assert len(st["held"]) == 21  # type: ignore[arg-type]


def test_stale_head_never_makes_a_task_look_merged(tmp_path: Path) -> None:
    """The heads are read, then the task's new generation commits and completes before the transaction:
    the stale (old) head equals the record, but the task changed state since the read, so it is unmerged."""
    clock = FakeClock()
    q = make_queue(tmp_path, clock, max_concurrent=None)
    t1, t3 = "T-001-01", "T-001-03"
    q.repo.record_merge("demo", "FEAT-001", t1, "m1", clock.now(), task_head="gen1")
    q.enqueue(qjob(id="D1", subject=t1, role="dev", payload={"files": ["api/**"]}))  # reopened: generation 2
    assert q.lease("w", ["stage"], 60) is not None
    q.enqueue(qjob(id="D3", subject=t3, role="dev", payload={"files": ["api/x.go"]}))  # later batch
    heads = {t1: "gen1"}
    race: list[bool] = [True]

    def task_heads(project: str, feature: str, check: set[str]) -> dict[str, str | None]:
        snapshot = dict(heads)  # what git returned …
        if race[0]:  # … then, before the lease transaction: D1 commits generation 2 and completes
            race[0] = False
            heads[t1] = "gen2"
            q.complete("D1")
        return snapshot

    q.task_heads = task_heads
    assert q.lease("w", ["stage"], 60) is None  # stale "gen1" == record, but D1 changed after the read
    assert q.lease("w", ["stage"], 60) is None  # fresh read: gen2 != record gen1
    q.repo.record_merge("demo", "FEAT-001", t1, "m2", clock.now(), task_head="gen2")  # re-merge verified
    got = q.lease("w", ["stage"], 60)
    assert got is not None and got.id == "D3"


def test_job_settled_after_the_snapshot_seq_counts_as_live(tmp_path: Path) -> None:
    """A task not live at the read gets a job that is enqueued, leased and settled before the transaction:
    its settle sequence number is above the snapshot's, so the stale head does not make it merged."""
    clock = FakeClock()
    q = make_queue(tmp_path, clock, max_concurrent=None)
    t1, t3 = "T-001-01", "T-001-03"
    q.repo.record_merge("demo", "FEAT-001", t1, "m1", clock.now(), task_head="gen1")
    q.enqueue(qjob(id="D3", subject=t3, role="dev", payload={"files": ["api/x.go"]}))
    q.enqueue(qjob(id="D1old", subject=t1, role="dev", payload={"files": ["api/**"]}, state="queued"))
    q.cancel("D1old")  # T1 has a dev job on record (fan-out batch 0), nothing live
    race = [True]

    def task_heads(project: str, feature: str, check: set[str]) -> dict[str, str | None]:
        assert check == {t1}  # not live at the read: checked, clean, head gen1
        if race[0]:  # … meanwhile a new generation runs on T1 and ends (e.g. dev escalates)
            race[0] = False
            q.enqueue(qjob(id="D1b", subject=t1, role="gate_code"))
            got = q.lease("other", ["stage"], 60)
            assert got is not None and got.id == "D1b"
            q.complete("D1b")
        return {t1: "gen1"}

    q.task_heads = task_heads
    assert q.lease("w", ["stage"], 60) is None  # D1b settled after the snapshot: T1 unmerged
    got = q.lease("w", ["stage"], 60)  # the next lease reads afresh (here: still gen1 = record)
    assert got is not None and got.id == "D3"


def test_failing_head_reader_warns_once_and_holds(tmp_path: Path, caplog: Any) -> None:
    q = make_queue(tmp_path, max_concurrent=None)
    q.repo.record_merge("demo", "FEAT-001", "T-001-01", "m1", q.clock.now(), task_head="gen1")
    q.enqueue(qjob(id="JOIN", subject="FEAT-001", role="pm"))
    q.enqueue(qjob(id="D1", subject="T-001-01", role="dev", state="queued"))
    q.cancel("D1")

    def broken(project: str, feature: str, check: set[str]) -> dict[str, str | None]:
        raise RuntimeError("repo moved")

    q.task_heads = broken
    with caplog.at_level("WARNING"):
        assert q.lease("w", ["stage"], 60) is None and q.lease("w", ["stage"], 60) is None
    warnings = [r for r in caplog.records if "repo moved" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].exc_info is None
