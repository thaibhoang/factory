from __future__ import annotations

import random
import subprocess
import sys
import textwrap
from datetime import timedelta
from pathlib import Path

import pytest

from factory.queue.sqlite import SqliteQueue, is_merged
from tests.fakes import FakeClock, make_services
from tests.queue.conftest import make_queue, qjob


def test_enqueue_is_idempotent_on_key(queue: SqliteQueue) -> None:
    a = queue.enqueue(qjob(idempotency_key="k1", payload={"x": 1}))
    b = queue.enqueue(qjob(idempotency_key="k1", payload={"x": 2}))
    assert a.id == b.id and b.payload == {"x": 1} and a.id.startswith("J")
    assert len(queue.jobs()) == 1


def test_lease_order_priority_then_not_before_then_id(queue: SqliteQueue, clock: FakeClock) -> None:
    t = clock.now()
    queue.enqueue(qjob(id="J3", subject="FEAT-003"))
    queue.enqueue(qjob(id="J2", subject="FEAT-002", not_before=t - timedelta(seconds=5)))
    queue.enqueue(qjob(id="J1", subject="FEAT-001"))
    queue.enqueue(qjob(id="J9", subject="FEAT-009", priority=5))
    queue.enqueue(qjob(id="J0", subject="FEAT-000", not_before=t + timedelta(hours=1)))
    queue.enqueue(qjob(id="JX", subject="FEAT-010", kind="other"))
    got = [queue.lease("w", ["stage"], 60) for _ in range(5)]
    assert [j.id if j else None for j in got] == ["J9", "J1", "J3", "J2", None]
    assert all(j.state == "leased" and j.attempts == 1 and j.lease_owner == "w" for j in got if j)


def test_fail_backoff_with_jitter_then_dead(queue: SqliteQueue, clock: FakeClock) -> None:
    j = queue.enqueue(qjob(max_attempts=2))
    leased = queue.lease("w", ["stage"], 60)
    assert leased is not None
    queue.fail(j.id, "boom", retry=True)
    after = queue.get(j.id)
    assert after is not None and after.state == "queued" and after.last_error == "boom"
    assert after.not_before is not None
    delay = (after.not_before - clock.t).total_seconds()
    assert 5.0 <= delay <= 5.0 * 1.25 + 0.01  # base * 2**0 * (1 + jitter * U)
    assert queue.lease("w", ["stage"], 60) is None  # not before the backoff
    clock.advance(10)
    assert queue.lease("w", ["stage"], 60) is not None
    queue.fail(j.id, "boom again", retry=True)
    dead = queue.get(j.id)
    assert dead is not None and dead.state == "dead" and dead.attempts == 2


def test_backoff_is_exponential_and_capped(tmp_path: Path) -> None:
    q = make_queue(tmp_path, jitter=0, backoff_base_s=5, backoff_max_s=30)
    assert [q.backoff_s(n) for n in (1, 2, 3, 4, 5)] == [5, 10, 20, 30, 30]
    qj = make_queue(tmp_path / "j", jitter=1, backoff_base_s=5, backoff_max_s=30)
    assert all(qj.backoff_s(n) <= 30 for n in range(1, 10) for _ in range(20))  # jitter never passes the cap


def test_heartbeat_must_be_inside_lease() -> None:
    import pytest
    from pydantic import ValidationError

    from factory.queue.sqlite import QueueConfig

    with pytest.raises(ValidationError):
        QueueConfig(lease_s=30, heartbeat_s=30)


def test_dead_jobs_emit_events(tmp_path: Path, clock: FakeClock) -> None:
    from factory.store import Store
    from factory.store.queue import QueueRepo
    from tests.fakes import RecordingSink

    sink = RecordingSink()
    q = SqliteQueue(QueueRepo(Store.open(tmp_path / "e.db").db), clock, events=sink)
    q.enqueue(qjob(id="A", max_attempts=1))
    q.enqueue(qjob(id="B", subject="FEAT-002", max_attempts=1))
    q.lease("w", ["stage"], 5)
    q.lease("w", ["stage"], 5)
    q.fail("A", "boom", retry=True)
    clock.advance(6)
    q.reap()
    dead = [(e.kind, e.job_id, e.data["attempts"]) for e in sink.events]
    assert dead == [("job.dead", "A", 1), ("job.dead", "B", 1)]
    assert "lease expired" in sink.events[1].data["error"]


def test_fail_without_retry_is_failed(queue: SqliteQueue) -> None:
    j = queue.enqueue(qjob())
    queue.lease("w", ["stage"], 60)
    queue.fail(j.id, "bad", retry=False)
    assert queue.get(j.id).state == "failed"  # type: ignore[union-attr]


def test_cancel(queue: SqliteQueue) -> None:
    a, b = queue.enqueue(qjob(id="A")), queue.enqueue(qjob(id="B"))
    assert queue.cancel(a.id)
    assert queue.lease("w", ["stage"], 60).id == b.id  # type: ignore[union-attr]
    assert queue.cancel(b.id) and not queue.cancel(b.id)
    assert queue.lease("w", ["stage"], 60) is None


def test_heartbeat_extends_and_only_for_owner(queue: SqliteQueue, clock: FakeClock) -> None:
    j = queue.enqueue(qjob())
    queue.lease("w1", ["stage"], 10)
    clock.advance(8)
    assert queue.heartbeat(j.id, "w1", 10)
    assert not queue.heartbeat(j.id, "w2", 10)
    clock.advance(8)  # 16 s after the lease, 8 s after the heartbeat: still held
    assert queue.lease("w2", ["stage"], 10) is None
    clock.advance(3)
    assert queue.lease("w2", ["stage"], 10).lease_owner == "w2"  # type: ignore[union-attr]
    assert not queue.heartbeat(j.id, "w1", 10)


def test_reap_requeues_expired_and_kills_exhausted(queue: SqliteQueue, clock: FakeClock) -> None:
    a = queue.enqueue(qjob(id="A", max_attempts=3))
    b = queue.enqueue(qjob(id="B", subject="FEAT-002", max_attempts=1))
    queue.lease("w", ["stage"], 5)
    queue.lease("w", ["stage"], 5)
    clock.advance(6)
    assert sorted(queue.reap()) == ["A", "B"]
    ga, gb = queue.get(a.id), queue.get(b.id)
    assert ga and ga.state == "queued" and ga.lease_owner is None and "lease expired" in (ga.last_error or "")
    assert gb and gb.state == "dead"


def test_stale_owner_cannot_complete_or_fail(queue: SqliteQueue, clock: FakeClock) -> None:
    j = queue.enqueue(qjob())
    queue.lease("old", ["stage"], 5)
    clock.advance(6)
    assert queue.lease("new", ["stage"], 5) is not None
    queue.complete(j.id, owner="old")
    queue.fail(j.id, "x", retry=True, owner="old")
    g = queue.get(j.id)
    assert g and g.state == "leased" and g.lease_owner == "new"
    queue.complete(j.id, owner="new")
    assert queue.get(j.id).state == "done"  # type: ignore[union-attr]


def test_limits_global_project_kind(tmp_path: Path) -> None:
    q = make_queue(
        tmp_path, max_concurrent=3, max_per_project=2, project_limits={"b": 1}, kind_limits={"x": 1}
    )
    for i, p in enumerate(["a", "a", "a", "b", "b"]):
        q.enqueue(qjob(id=f"J{i}", project=p, subject=f"FEAT-00{i}"))
    q.enqueue(qjob(id="K1", kind="x", project="c"))
    q.enqueue(qjob(id="K2", kind="x", project="c"))
    got = [q.lease("w", ["stage", "x"], 60) for _ in range(4)]
    ids = [j.id if j else None for j in got]
    assert ids == ["J0", "J1", "J3", None]  # a capped at 2, b at 1, global cap 3
    q.complete("J0")
    assert q.lease("w", ["stage", "x"], 60).id == "J2"  # type: ignore[union-attr]
    q.complete("J1")
    assert q.lease("w", ["stage", "x"], 60).id == "K1"  # type: ignore[union-attr]
    q.complete("J2")
    assert q.lease("w", ["stage", "x"], 60) is None  # K2: kind x capped at 1; J4: project b capped at 1


def test_pause_switch(queue: SqliteQueue) -> None:
    queue.enqueue(qjob())
    queue.pause()
    assert queue.paused() and queue.lease("w", ["stage"], 60) is None
    assert queue.status()["paused"] is True
    queue.resume()
    assert queue.lease("w", ["stage"], 60) is not None


def test_random_sequences_keep_invariants(tmp_path: Path) -> None:
    """Property-style: random enqueue/lease/heartbeat/complete/fail/reap/advance sequences."""
    for seed in range(6):
        rng = random.Random(seed)
        clock = FakeClock()
        q = make_queue(tmp_path / f"s{seed}", clock, max_concurrent=None)
        owners = ["w1", "w2", "w3"]
        held: dict[str, str] = {}  # job id -> owner that believes it holds the lease (unexpired)
        attempts: dict[str, int] = {}
        enqueued: set[str] = set()
        for _ in range(250):
            op = rng.choice(["enq", "lease", "lease", "beat", "done", "fail", "reap", "advance"])
            if op == "enq":
                j = q.enqueue(
                    qjob(
                        subject=f"FEAT-{rng.randrange(40):03d}",
                        max_attempts=rng.randint(1, 4),
                        idempotency_key=f"k{rng.randrange(30)}",
                    )
                )
                enqueued.add(j.id)
            elif op == "lease":
                owner = rng.choice(owners)
                live = {  # leases not expired yet: nobody else may get these jobs
                    j.id for j in q.jobs(state="leased") if j.lease_until and j.lease_until > clock.t
                }
                j = q.lease(owner, ["stage"], rng.choice([1, 5, 30]))
                if j is not None:
                    assert j.id not in live, "job leased while another owner holds it"
                    held[j.id] = owner
            elif op in ("beat", "done", "fail") and held:
                jid = rng.choice(sorted(held))
                owner = held[jid]
                if op == "beat":
                    q.heartbeat(jid, owner, 5)
                elif op == "done":
                    q.complete(jid, owner=owner)
                    held.pop(jid)
                else:
                    q.fail(jid, "err", retry=rng.random() < 0.8, owner=owner)
                    held.pop(jid)
            elif op == "reap":
                q.reap()
            else:
                clock.advance(rng.choice([0.5, 2, 10]))
            jobs = {j.id: j for j in q.jobs()}
            assert set(jobs) == enqueued, "job lost or invented"
            for jid, j in jobs.items():
                assert j.attempts >= attempts.get(jid, 0), "attempts decreased"
                attempts[jid] = j.attempts
                assert j.attempts <= j.max_attempts
                assert (j.state == "leased") == (j.lease_owner is not None)


def test_two_processes_never_double_lease(tmp_path: Path) -> None:
    """Both processes lease at the same time (start barrier, a short pause per lease) from one DB."""
    db = tmp_path / "state" / "factory.db"
    s = make_services(tmp_path)  # creates the DB with all migrations
    s.store.close()
    q = make_queue_at(db)
    n = 80
    for i in range(n):
        q.enqueue(qjob(id=f"J{i:03d}", subject=f"FEAT-{i:03d}"))
    go = tmp_path / "go"
    script = textwrap.dedent(
        f"""
        import pathlib, sys, time
        from factory.queue.sqlite import QueueConfig, SqliteQueue
        from factory.store import Store
        from factory.store.queue import QueueRepo
        from factory.system import SystemClock
        q = SqliteQueue(QueueRepo(Store.open(pathlib.Path({str(db)!r})).db), SystemClock(),
                        QueueConfig(max_concurrent=None))
        print("ready", flush=True)
        while not pathlib.Path({str(go)!r}).exists():
            time.sleep(0.005)
        got = []
        while (j := q.lease(sys.argv[1], ["stage"], 600)) is not None:
            got.append(j.id)
            time.sleep(0.002)  # "start the job": lets the other process interleave
        print(" ".join(got), flush=True)
        """
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", script, f"p{i}"], stdout=subprocess.PIPE, text=True)
        for i in range(2)
    ]
    for p in procs:
        assert p.stdout is not None and p.stdout.readline().strip() == "ready"
    go.touch()
    outs = [p.communicate(timeout=60)[0].split() for p in procs]
    assert all(p.returncode == 0 for p in procs)
    assert outs[0] and outs[1], f"no concurrency: split {len(outs[0])}/{len(outs[1])}"
    assert not set(outs[0]) & set(outs[1])
    assert sorted(outs[0] + outs[1]) == [f"J{i:03d}" for i in range(n)]
    assert all(j.attempts == 1 and j.state == "leased" for j in q.jobs())


def make_queue_at(db: Path) -> SqliteQueue:
    from factory.store import Store
    from factory.store.queue import QueueRepo
    from factory.system import SystemClock

    return SqliteQueue(QueueRepo(Store.open(db).db), SystemClock())


def test_enqueue_takes_fanout_declarations_from_task_card(queue: SqliteQueue) -> None:
    cards = {"T-001-01": {"code": ["api/**"], "after": ["T-001-00"]}, "T-001-02": {}}
    queue.task_meta = lambda project, task: cards[task]
    a = queue.enqueue(qjob(id="A", subject="T-001-01", payload={"files": ["x"], "worktree": "/w"}))
    assert a.payload == {"files": ["api/**"], "after": ["T-001-00"], "worktree": "/w"}  # card wins
    b = queue.enqueue(qjob(id="B", subject="T-001-02", payload={"files": ["y"]}))
    assert b.payload == {"files": ["y"]}  # no card data: the payload is the fallback
    c = queue.enqueue(qjob(id="C", subject="T-001-01", role="gate_code"))
    assert c.payload == {}  # only dev task jobs carry declarations

    def broken(project: str, task: str) -> dict[str, object]:
        raise RuntimeError("ctxkit down")

    queue.task_meta = broken
    assert queue.enqueue(qjob(id="D", subject="T-001-03", payload={"files": ["z"]})).payload == {
        "files": ["z"]
    }


def test_staged_enqueue_is_atomic_and_keyed_by_parent(tmp_path: Path, clock: FakeClock) -> None:
    from factory.store import Store
    from factory.store.queue import QueueRepo
    from tests.fakes import RecordingSink

    sink = RecordingSink()
    queue = SqliteQueue(QueueRepo(Store.open(tmp_path / "s.db").db), clock, events=sink)
    parent = qjob(id="GP", subject="FEAT-001", role="gate_plan")
    with queue.staged(parent):
        a = queue.enqueue(qjob(subject="T-001-01", idempotency_key="T-001-01:dev:H1"))
        queue.enqueue(qjob(subject="T-001-02", idempotency_key="T-001-02:dev:H1"))
        join = queue.enqueue(qjob(subject="FEAT-001", role="pm", idempotency_key="FEAT-001:pm:tasks-done:ab"))
        assert queue.jobs() == []  # nothing visible until the stage returns
    assert a.idempotency_key == "T-001-01:from:GP" and join.idempotency_key == "FEAT-001:pm:tasks-done:ab"
    assert len(queue.jobs()) == 3 and queue.get(a.id) is not None  # the reported id is the stored one
    with queue.staged(parent):  # the same parent re-run after a crash, now routing elsewhere: nothing new
        again = queue.enqueue(qjob(subject="T-001-01", role="pm", idempotency_key="T-001-01:pm:H2"))
    assert len(queue.jobs()) == 3 and again.id == a.id and again.role == "dev"  # the first decision wins

    try:
        with queue.staged(qjob(id="X", subject="FEAT-002")):
            lost = queue.enqueue(qjob(subject="T-002-01"))
            raise RuntimeError("stage crashed")
    except RuntimeError:
        pass
    assert len(queue.jobs()) == 3  # a crashed stage enqueues nothing …
    assert [(e.kind, e.job_id) for e in sink.events] == [("job.enqueue_discarded", lost.id)]  # … and says so
    assert queue.enqueue(qjob(id="Y", subject="FEAT-003")).id == "Y"  # staging is over


def test_staged_enqueue_needs_the_parent_lease(queue: SqliteQueue, clock: FakeClock) -> None:
    queue.enqueue(qjob(id="P", subject="T-001-01", role="gate_code"))
    p = queue.lease("w1", ["stage"], 10)
    assert p is not None
    clock.advance(11)
    queue.reap()  # w1 lost the lease (e.g. paused machine); someone else may run P now
    with queue.staged(p, owner="w1"):
        queue.enqueue(qjob(subject="T-001-01", role="qa"))
    assert [j.id for j in queue.jobs()] == ["P"]
    q2 = queue.lease("w2", ["stage"], 10)
    assert q2 is not None
    with queue.staged(q2, owner="w2"):
        queue.enqueue(qjob(subject="T-001-01", role="qa"))
    assert len(queue.jobs()) == 2


def test_unknown_after_dependency_waits(queue: SqliteQueue, clock: FakeClock) -> None:
    queue.enqueue(qjob(id="J1", subject="T-001-01", payload={"files": ["a"], "after": ["T-001-09"]}))
    assert queue.lease("w", ["stage"], 60) is None
    assert "T-001-09" in (queue.hold_reason(queue.get("J1")) or "")  # type: ignore[arg-type]
    queue.repo.record_merge("demo", "FEAT-001", "T-001-09", "x", clock.now())
    assert queue.lease("w", ["stage"], 60) is not None


H1, H2 = "head-gen1", "head-gen2"


@pytest.mark.parametrize(
    ("recorded", "current", "live", "merged"),
    [
        (None, H1, False, False),  # first generation, never merged (or its merge failed)
        (H1, H1, False, True),  # verified merge of the current head, nothing running
        (H1, H1, True, False),  # qa still leased through the merge / crash before complete() (job re-queued)
        (
            H1,
            H2,
            False,
            False,
        ),  # reopened: new commits; re-merge failed (dirty, error, conflict, red) or not tried
        (H1, None, False, False),  # reopened, new work not committed (pre-commit hook, stale index.lock)
        (H1, H2, True, False),  # reopened generation running (dev, gate_code) before any merge
        (H2, H2, False, True),  # the re-merge passed verify and recorded the new head
        (H1, None, False, False),  # task branch unknown (deleted, git failure)
        (None, None, False, False),
    ],
    ids=[
        "no-record",
        "merged",
        "merged-but-job-live",
        "reopened-remerge-failed-or-escalated",
        "reopened-uncommitted",
        "reopened-running",
        "remerged",
        "branch-unknown",
        "nothing",
    ],
)
def test_is_merged_table(recorded: str | None, current: str | None, live: bool, merged: bool) -> None:
    assert is_merged(recorded, current, live) is merged
