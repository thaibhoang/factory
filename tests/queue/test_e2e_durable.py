"""A feature through every role with the real Orchestrator + FakeRunner, the durable queue and worker,
real git worktrees and the merge queue (the orchestrator's own fan-out and join, no hand-made payloads)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory import events as ev
from factory.models import AgentRequest, Job
from factory.orchestrator import Orchestrator
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import TASK_MERGED, DurableWorker
from factory.runners.fake import FakeRunner, FakeTurn
from factory.system import GitCli, SubprocessProc
from tests.fakes import make_config, make_services
from tests.helpers import ho

F, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"
VERIFY = {"cmd": "go test ./...", "result": "pass"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def write(name: str, text: str) -> object:
    def effect(req: AgentRequest) -> None:
        (req.cwd / name).write_text(text)

    return effect


def script(r: FakeRunner, seen: dict[str, Any]) -> None:
    r.add(
        "ba", FakeTurn(ho(F, "ba", "gate_spec", "needs_review"), effect=write("SPEC.md", "spec\n")), subject=F
    )  # type: ignore[arg-type]
    r.add("gate_spec", ho(F, "gate_spec", "pm", "approved"), subject=F)
    r.add("pm", ho(F, "pm", "tech", "ready_for_plan"), subject=F)
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)
    for t, f in ((T1, "one.go"), (T2, "two.go")):

        def dev(req: AgentRequest, f: str = f) -> None:
            assert (req.cwd / "SPEC.md").read_text() == "spec\n"  # the task forked from the committed spec
            if "first_dev" not in seen:  # both dev jobs are queued now: which one does the queue hold?
                q = seen["queue"]
                seen["first_dev"] = req.subject
                seen["held"] = {
                    j.subject for j in q.jobs(state="queued") if j.role == "dev" and q.hold_reason(j)
                }
            (req.cwd / f).write_text("package x\n")

        r.add(
            "dev",
            FakeTurn(ho(t, "dev", "gate_code", "ready_for_review", verify=VERIFY), effect=dev),
            subject=t,
        )
        r.add("gate_code", ho(t, "gate_code", "qa", "approved"), subject=t)
        r.add("qa", ho(t, "qa", "pm", "done", verify=VERIFY), subject=t)
    r.add("pm", ho(F, "pm", "human", "needs_human", next="merge the feature PR"), subject=F)


CARDS: dict[str, dict[str, dict[str, Any]]] = {
    "undeclared": {},
    "disjoint": {T1: {"code": ["one.go"]}, T2: {"code": ["two.go"]}},
    "overlap": {T1: {"code": ["*.go"]}, T2: {"code": ["two.go"]}},
    "after": {T1: {"code": ["one.go"], "after": [T2]}, T2: {"code": ["two.go"]}},
}


@pytest.mark.parametrize("cards", list(CARDS))
def test_feature_flows_with_durable_queue_worktrees_and_merges(tmp_path: Path, cards: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "README").write_text("r\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "merge_verify": [], "poll_s": 0.01},
        worker={"kind": "durable"},
    )
    proc = SubprocessProc()
    s = make_services(tmp_path, cfg, proc=proc, git=GitCli(proc))
    runner, q, w = s.runner, s.queue, s.worker
    assert isinstance(runner, FakeRunner) and isinstance(q, SqliteQueue) and isinstance(w, DurableWorker)
    seen: dict[str, Any] = {"queue": q}
    script(runner, seen)
    meta = CARDS[cards]
    object.__setattr__(s.context, "task_meta", lambda project, wt, task: meta.get(task, {}))  # the task cards
    orch = Orchestrator(cfg, s)
    q.enqueue(Job(id="J0", project="demo", subject=F, role="ba"))
    for _ in range(40):
        if w.work(orch, once=True) == 0:
            break
    assert runner.pending() == 0
    calls = [(c.role, c.subject) for c in runner.calls]
    i = calls.index
    if cards == "disjoint":  # one batch: neither dev waits
        assert seen["held"] == set()
    elif cards == "after":  # T1 waits for T2's merge
        assert seen["first_dev"] == T2 and seen["held"] == {T1} and i(("dev", T1)) > i(("qa", T2))
    else:  # undeclared tasks run alone, overlapping ones in separate batches: T2 waits for T1's merge
        assert seen["first_dev"] == T1 and seen["held"] == {T2} and i(("dev", T2)) > i(("qa", T1))
    assert calls[-1] == ("pm", F) and len(calls) == 12  # the pm join comes after both merges
    merged = [e.subject for e in s.store.events.list(kind=TASK_MERGED)]
    assert sorted(merged) == [T1, T2]
    assert [e.subject for e in s.store.events.list(kind=ev.ESCALATED)] == [F]
    feat = tmp_path / "state" / "wt" / "demo" / F
    assert {"SPEC.md", "one.go", "two.go"} <= {p.name for p in feat.iterdir()}
    assert git(feat, "status", "--porcelain") == ""
    assert all(j.state == "done" for j in q.jobs())
    s.store.close()
