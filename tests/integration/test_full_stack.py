"""Every block together: a config like factory.example.yaml with all plugins, the sqlite queue and its durable
worker, the local sandbox, scripted agents (FakeRunner) and a real tmp git repo holding a tiny Go project.
Verify really runs `go build` / `go test` on each author run."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import events as ev
from factory.cli import app
from factory.config import FactoryConfig, load_config
from factory.models import AgentRequest, Job, Usage
from factory.orchestrator import Orchestrator
from factory.queue.sqlite import SqliteQueue
from factory.queue.worker import TASK_MERGED, DurableWorker
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services
from factory.store.cost import CostRepo
from factory.system import GitCli, SubprocessProc
from tests.fakes import make_services
from tests.helpers import ho

pytestmark = pytest.mark.skipif(shutil.which("go") is None, reason="needs the go toolchain")

F, T1, T2 = "FEAT-012", "T-012-01", "T-012-02"
VERIFY = {"cmd": "go test ./...", "result": "pass"}
PLUGINS = [
    "factory.verify",
    "factory.cost",
    "factory.trace",
    "factory.sandbox",
    "factory.queue",
    "factory.evals",
    "factory.learning",
]
GO_TEST = """package calc

import "testing"

func TestAdd(t *testing.T) {
\tif Add(1, 2) != 3 {
\t\tt.Errorf("bad")
\t}
}
"""
SUB_TEST = """package calc

import "testing"

func TestSub(t *testing.T) {
\tif Sub(3, 1) != 2 {
\t\tt.Errorf("bad sub")
\t}
}
"""


def sh(cwd: Path, *argv: str) -> str:
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def go_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    sh(repo, "git", "init", "-q", "-b", "main")
    (repo / "go.mod").write_text("module example.com/fx\n\ngo 1.21\n")
    (repo / "calc").mkdir()
    (repo / "calc/calc.go").write_text("package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    (repo / "calc/calc_test.go").write_text(GO_TEST)
    (repo / ".factory").mkdir()
    (repo / ".factory/protected.yaml").write_text("[calc/calc_test.go]\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "base")


def full_config(tmp_path: Path) -> Path:
    """factory.yaml shaped like the example, every block on, sqlite queue + durable worker, local sandbox."""
    doc: dict[str, Any] = {
        "state_dir": "./state",
        "plugins": PLUGINS,
        "runner": {"kind": "fake"},
        "context": {"kind": "null"},
        "worker": {"kind": "durable"},
        "projects": {
            "demo": {"repo_path": "./repo", "base_branch": "main", "stack": "go", "approve_spec": False}
        },
        "verify": {"roles": ["dev", "qa"], "network": "none"},
        "cost": {"tz": "UTC", "loop": {"enabled": True, "same_call": 4}},
        "trace": {"transcripts": True},
        "sandbox": {"kind": "local"},
        "queue": {"kind": "sqlite", "workers": 1, "poll_s": 0.01, "worktrees": True, "fanout": True},
        "evals": {"max_steps": 60},
        "learning": {"window_days": 14},
    }
    path = tmp_path / "factory.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return path


@pytest.fixture(autouse=True)
def no_git_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh server user: no global/system git config, so no identity. Factory commits bring their own."""
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(k, raising=False)


def services(tmp_path: Path) -> tuple[FactoryConfig, Services]:
    go_repo(tmp_path / "repo")
    cfg = load_config(full_config(tmp_path))
    proc = SubprocessProc()
    git = GitCli(proc, identity=(cfg.git.author_name, cfg.git.author_email))  # as build_services makes it
    s = make_services(tmp_path, cfg, proc=proc, git=git)
    assert isinstance(s.queue, SqliteQueue) and isinstance(s.worker, DurableWorker)
    assert isinstance(s.runner, FakeRunner)
    return cfg, s


MUL = "package calc\n\nfunc Mul(a, b int) int { return a * b }\n"
USAGE = Usage(input_tokens=1200, output_tokens=300, cost_usd=0.05, num_turns=3)


def turn(text: str, effect: Any = None) -> FakeTurn:
    return FakeTurn(text=text, usage=USAGE, effect=effect)


def files(content: dict[str, str]) -> Any:
    def effect(req: AgentRequest) -> None:
        for name, text in content.items():
            p = req.cwd / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    return effect


def drain(s: Services, orch: Orchestrator, limit: int = 60) -> None:
    for _ in range(limit):
        if s.worker.work(orch, once=True) == 0:
            return
    raise AssertionError("worker did not drain the queue")


CARDS: list[dict[str, Any]] = [  # pm's task cards, declared in its handoff (`tasks:`, stored by NullContext)
    {
        "id": T1,
        "title": "Sub",
        "code": ["calc/sub.go", "calc/sub_test.go"],
        "labels": ["backend"],
        "acs": ["AC1"],
    },
    {"id": T2, "title": "Mul", "code": ["calc/mul.go"], "after": [T1], "labels": ["trivial"], "acs": ["AC2"]},
]


def test_feature_through_every_block(tmp_path: Path) -> None:
    cfg, s = services(tmp_path)
    r = s.runner
    assert isinstance(r, FakeRunner)
    r.add("ba", turn(ho(F, "ba", "gate_spec", "needs_review"), files({"SPEC.md": "spec\n"})), subject=F)
    r.add("gate_spec", turn(ho(F, "gate_spec", "pm", "approved")), subject=F)
    r.add("pm", turn(ho(F, "pm", "tech", "ready_for_plan", refs=[T1, T2], tasks=CARDS)), subject=F)
    r.add("tech", turn(ho(F, "tech", "gate_plan", "needs_review", refs=[T1, T2])), subject=F)
    r.add("gate_plan", turn(ho(F, "gate_plan", "dev", "approved")), subject=F)
    ready = {t: ho(t, "dev", "gate_code", "ready_for_review", verify=VERIFY) for t in (T1, T2)}
    broken = "package calc\n\nfunc Sub(a, b int) int {\n\treturn a - y\n}\n"
    fixed = "package calc\n\nfunc Sub(a, b int) int { return a - b }\n"
    r.add(
        "dev",
        # claims a pass, does not build
        turn(ready[T1], files({"calc/sub.go": broken, "calc/sub_test.go": SUB_TEST})),
        turn(ready[T1], files({"calc/sub.go": fixed})),
        subject=T1,
    )
    r.add("dev", turn(ready[T2], files({"calc/mul.go": MUL})),
          subject=T2)
    for t in (T1, T2):
        r.add("gate_code", turn(ho(t, "gate_code", "qa", "approved")), subject=t)
        r.add("qa", turn(ho(t, "qa", "pm", "done", verify=VERIFY)), subject=t)
    r.add("pm", turn(ho(F, "pm", "human", "needs_human", next="open the feature PR")), subject=F)
    orch = Orchestrator(cfg, s)
    s.queue.enqueue(Job(id="J0", project="demo", subject=F, role="ba"))
    drain(s, orch)

    assert r.pending() == 0
    calls = [(c.role, c.subject) for c in r.calls]
    assert calls[:5] == [("ba", F), ("gate_spec", F), ("pm", F), ("tech", F), ("gate_plan", F)]
    assert calls[-1] == ("pm", F)
    # verify ran on every dev/qa run and blocked T1's first attempt before gate_code saw it
    vf = s.store.events.list(kind=ev.VERIFY_FINISHED)
    by_subject = [(e.subject, e.role, e.data["passed"]) for e in vf]
    assert by_subject.count((T1, "dev", False)) == 1
    assert (T1, "dev", True) in by_subject and (T2, "dev", True) in by_subject
    assert calls.index(("dev", T1)) < calls.index(("gate_code", T1))
    assert [c for c in calls if c == ("dev", T1)] == [("dev", T1)] * 2
    assert calls.index(("gate_code", T1)) > [i for i, c in enumerate(calls) if c == ("dev", T1)][1]
    sys_h = [h for h in s.store.context.handoffs("demo", T1) if h.from_role == "system"]
    assert [(h.to_role, h.status) for h in sys_h] == [("dev", "verify_failed")]
    # task card ordering + labels: T2 waits for T1 (after), its dev job carries the card label
    assert calls.index(("dev", T2)) > calls.index(("qa", T1))
    t2_dev = next(j for j in s.queue.jobs() if j.subject == T2 and j.role == "dev")
    assert t2_dev.payload["labels"].get("trivial") == "true"
    assert [e.data["acs"] for e in s.store.events.list(kind=ev.TASK_DONE)] == [1, 1]
    # merge queue: both tasks merged into the feature branch, feature done after both
    merged = [e.subject for e in s.store.events.list(kind=TASK_MERGED)]
    assert sorted(merged) == [T1, T2]
    assert isinstance(s.queue, SqliteQueue) and s.queue.repo.merged_tasks("demo", F) == {T1, T2}
    done = s.store.events.list(kind=ev.FEATURE_DONE)
    assert [e.subject for e in done] == [F]
    order = [e.kind for e in s.store.events.list() if e.kind in (TASK_MERGED, ev.FEATURE_DONE)]
    assert order == [TASK_MERGED, TASK_MERGED, ev.FEATURE_DONE]  # done means merged
    feat = cfg.state_dir / "wt" / "demo" / F
    assert {"sub.go", "sub_test.go", "mul.go"} <= {p.name for p in (feat / "calc").iterdir()}
    assert sh(feat, "git", "status", "--porcelain") == ""
    sh(feat, "go", "test", "./...")
    authors = set(sh(feat, "git", "log", "--format=%an <%ae>", "main..HEAD").splitlines())
    assert authors == {"factory <factory@localhost>"}  # config `git:` defaults, no user git config needed
    # no duplicate jobs: one stage job per idempotency key and per (subject, role, handoff)
    jobs = s.queue.jobs()
    assert all(j.state == "done" for j in jobs), [(j.subject, j.role, j.state) for j in jobs]
    keys = Counter(j.idempotency_key for j in jobs if j.idempotency_key)
    assert max(keys.values()) == 1
    assert len(jobs) == len(calls)
    # cost: usage recorded per run, budgets checked
    runs = [e.run_id for e in s.store.events.list(kind=ev.RUN_FINISHED)]
    assert len(runs) == len(calls)
    repo = CostRepo(s.store.db)
    costs = [repo.get(rid) for rid in runs if rid]
    assert all(c is not None and c.cost_usd == pytest.approx(0.05) for c in costs)
    assert not s.store.events.list(kind=ev.BUDGET_EXCEEDED)
    assert all(c.max_cost_usd is not None and 0 < c.max_cost_usd <= 10 for c in r.calls)  # per_run_usd cap
    s.store.close()

    # `factory report --json` on the resulting DB
    res = CliRunner().invoke(app, ["--config", str(tmp_path / "factory.yaml"), "report", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.output)
    assert doc["totals"]["runs"] == len(calls)
    assert doc["totals"]["cost_usd"] == pytest.approx(0.05 * len(calls))


def bash_call(i: int) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": f"tu{i}", "name": "Bash", "input": {"command": "ls"}}]
        },
    }


def test_protected_test_edit_caught_and_runaway_stream_killed(tmp_path: Path) -> None:
    cfg, s = services(tmp_path)
    r = s.runner
    assert isinstance(r, FakeRunner)
    cheat = GO_TEST.replace("Add(1, 2) != 3", "false")
    r.add("dev", turn(ho(T1, "dev", "gate_code", "ready_for_review", verify=VERIFY),
                      files({"calc/calc_test.go": cheat})), subject=T1)
    r.add("dev", FakeTurn(text="", usage=USAGE, events=[bash_call(i) for i in range(10)]), subject=T2)
    orch = Orchestrator(cfg, s)
    for job in (Job(id="J2", project="demo", subject=T2, role="dev"), Job(id="J1", project="demo", subject=T1,
                                                                             role="dev")):
        s.queue.enqueue(job)  # the runaway T2 run, then T1's cheat (its verify_failed retry stays queued)
        assert s.worker.work(orch, once=True) == 1
    assert [(c.role, c.subject) for c in r.calls] == [("dev", T2), ("dev", T1)]
    (h,) = [h for h in s.store.context.handoffs("demo", T1) if h.from_role == "system"]
    assert h.status == "verify_failed"
    assert any(f.source == "anticheat" and f.sev == "blocker" and "calc_test.go" in f.at for f in h.findings)
    assert ("gate_code", T1) not in [(c.role, c.subject) for c in r.calls]
    (loop,) = s.store.events.list(kind=ev.LOOP_DETECTED)
    assert loop.subject == T2 and loop.data["rule"] == "same_call"
    killed = s.store.events.list(kind=ev.RUN_KILLED)
    assert [e.subject for e in killed] == [T2]
    assert [e.subject for e in s.store.events.list(kind=ev.ESCALATED)] == [T2]
    s.store.close()
