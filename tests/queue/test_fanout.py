from __future__ import annotations

from pathlib import Path

import pytest

from factory.queue.fanout import (
    FanoutError,
    TaskDecl,
    admissible,
    decl_from_payload,
    globs_overlap,
    plan_batches,
)
from tests.fakes import FakeClock
from tests.queue.conftest import make_queue, qjob


@pytest.mark.parametrize(
    ("a", "b", "overlap"),
    [
        ("src/a.go", "src/a.go", True),
        ("src/a.go", "src/b.go", False),
        ("src", "src/a.go", True),  # directory contains file
        ("./src/", "src/a.go", True),
        ("src/a", "src/ab.go", False),  # literal paths: no false prefix match
        ("src/api/**", "src/web/**", False),
        ("src/api/**", "src/api/handler.go", True),
        ("src/**", "src/api/*.go", True),
        ("src/*.go", "docs/readme.md", False),
        ("*.go", "docs/readme.md", True),  # conservative: unanchored glob may touch anything
        ("docs/*.md", "docs/readme.md", True),
        ("docs/*.md", "src/readme.md", False),
        ("", "src/a.go", True),
        ("src//a.go", "src/a.go", True),  # normalised spellings
        ("src/x/../a.go", "src/a.go", True),
        ("src/{a,b}/**", "src/a/x.go", True),  # brace globs are globs
        ("src/{a,b}/**", "web/a/x.go", False),
    ],
)
def test_overlap_table(a: str, b: str, overlap: bool) -> None:
    assert globs_overlap(a, b) is overlap
    assert globs_overlap(b, a) is overlap


def t(tid: str, files: tuple[str, ...] = (), after: tuple[str, ...] = ()) -> TaskDecl:
    return TaskDecl(tid, files, after)


def test_disjoint_tasks_share_a_batch_overlapping_split() -> None:
    tasks = [
        t("T-001-01", ("api/**",)),
        t("T-001-02", ("web/**",)),
        t("T-001-03", ("api/users.go",)),
        t("T-001-04", ("docs/x.md",)),
    ]
    assert plan_batches(tasks) == [["T-001-01", "T-001-02", "T-001-04"], ["T-001-03"]]


def test_undeclared_tasks_run_alone() -> None:
    tasks = [t("T-001-01", ("a/**",)), t("T-001-02"), t("T-001-03", ("b/**",))]
    assert plan_batches(tasks) == [["T-001-01", "T-001-03"], ["T-001-02"]]
    assert plan_batches([t("T-001-01"), t("T-001-02", ("a",))]) == [["T-001-01"], ["T-001-02"]]


def test_dependencies_order_batches() -> None:
    tasks = [
        t("T-001-01", ("a/**",), after=("T-001-03",)),
        t("T-001-02", ("b/**",)),
        t("T-001-03", ("c/**",)),
        t("T-001-04", ("d/**",), after=("T-001-01", "T-009-09")),  # unknown dep ignored
    ]
    assert plan_batches(tasks) == [["T-001-02", "T-001-03"], ["T-001-01"], ["T-001-04"]]


def test_cycle_is_an_error() -> None:
    with pytest.raises(FanoutError):
        plan_batches([t("T-001-01", ("a",), ("T-001-02",)), t("T-001-02", ("b",), ("T-001-01",))])


def test_admissible_waits_for_earlier_batches_merged() -> None:
    tasks = [t("T-001-01", ("a/**",)), t("T-001-02", ("a/x",)), t("T-001-03", ("b/**",))]
    assert admissible("T-001-01", tasks, set()) and admissible("T-001-03", tasks, set())
    assert not admissible("T-001-02", tasks, {"T-001-01"})
    assert admissible("T-001-02", tasks, {"T-001-01", "T-001-03"})
    assert admissible("T-009-01", tasks, set())


def test_decl_from_payload() -> None:
    assert decl_from_payload("T-1", {"files": "a/**", "after": ["T-0"]}) == TaskDecl(
        "T-1", ("a/**",), ("T-0",)
    )
    assert decl_from_payload("T-1", {"code": ["x", "y"]}).files == ("x", "y")
    assert decl_from_payload("T-1", {"files": 3}) == TaskDecl("T-1")


def test_queue_holds_later_batches_until_merged(tmp_path: Path) -> None:
    clock = FakeClock()
    q = make_queue(tmp_path, clock, max_concurrent=None)
    for tid, files in [("T-001-01", ["api/**"]), ("T-001-02", ["api/x.go"]), ("T-001-03", ["web/**"])]:
        q.enqueue(qjob(id=f"J{tid}", subject=tid, role="dev", payload={"files": files}))
    q.enqueue(qjob(id="JZ", subject="T-001-02", role="gate_code"))  # gating applies to dev jobs only
    leased = [j.subject + ":" + str(j.role) for j in iter(lambda: q.lease("w", ["stage"], 60), None)]
    assert leased == ["T-001-01:dev", "T-001-03:dev", "T-001-02:gate_code"]
    q.complete("JT-001-01")
    q.repo.record_merge("demo", "FEAT-001", "T-001-01", "abc", clock.now())
    assert q.lease("w", ["stage"], 60) is None  # T-001-03 (batch 0) is not merged yet
    q.repo.record_merge("demo", "FEAT-001", "T-001-03", "def", clock.now())
    assert q.lease("w", ["stage"], 60) is None  # recorded, but T-001-03's job is still live: not merged yet
    q.complete("JT-001-03")
    assert q.lease("w", ["stage"], 60) is None  # one job per subject: JZ still runs on T-001-02
    q.complete("JZ")
    nxt = q.lease("w", ["stage"], 60)
    assert nxt is not None and nxt.subject == "T-001-02"


def test_fanout_off_without_worktrees(tmp_path: Path) -> None:
    q = make_queue(tmp_path, worktrees=False)
    for tid in ("T-001-01", "T-001-02"):
        q.enqueue(qjob(id=f"J{tid}", subject=tid, payload={"files": ["same"]}))
    assert q.lease("w", ["stage"], 60) and q.lease("w", ["stage"], 60)


def test_status_lists_held_jobs(tmp_path: Path) -> None:
    q = make_queue(tmp_path, max_concurrent=None)
    for tid in ("T-001-01", "T-001-02"):
        q.enqueue(qjob(id=f"J{tid}", subject=tid, payload={"files": ["same.go"]}))
    q.enqueue(qjob(id="JPM", subject="FEAT-001", role="pm"))
    assert q.lease("w", ["stage"], 60).subject == "T-001-01"  # type: ignore[union-attr]
    held = {h["id"]: h["reason"] for h in q.status()["held"]}  # type: ignore[union-attr]
    assert held == {
        "JT-001-02": "fan-out waits for merge of T-001-01",
        "JPM": "join waits for merge of T-001-01, T-001-02",
    }
