"""Outages (usage limit, login, API, docker): the job waits, nobody is blamed, the queue goes on by itself."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory import events as ev
from factory.cli import app
from factory.config import FactoryConfig
from factory.hooks import HookRegistry
from factory.human import HumanService
from factory.models import AgentRequest, AgentResult, ExecSpec, Job, OutageInfo, StageResult
from factory.orchestrator import Orchestrator
from factory.ports import Outage
from factory.queue.sqlite import SqliteQueue
from factory.runners.claude_code import ClaudeCodeRunner
from factory.runners.fake import FakeRunner
from factory.sandbox import DockerSandbox, SandboxConfig
from factory.services import Services
from factory.worker import run_next
from tests.fakes import FakeClock, FakeProc, make_config, make_services
from tests.helpers import ho, stage_job
from tests.queue.conftest import StubOrch, ok_result, qjob
from tests.test_claude_runner import FakeHandle, FakeSpawner, req

F = "FEAT-001"
RESET = 1798092600  # recorded from a real run that hit the 5-hour limit
LIMIT = OutageInfo(kind="usage_limit", reason="You've hit your 5-hour limit")


# -- what the runner recognises
def _run(tmp_path: Path, *events: dict[str, Any]) -> AgentResult:
    lines = [json.dumps(e) + "\n" for e in events]
    return ClaudeCodeRunner(spawner=FakeSpawner(FakeHandle(lines))).run(req(tmp_path))


def _failed(text: str, code: int | None = None) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": text,
        "api_error_status": code,
        "terminal_reason": "api_error",
    }


def _window(status: str) -> dict[str, Any]:
    return {"type": "rate_limit_event", "rate_limit_info": {"status": status, "resetsAt": RESET}}


def _says(error: str | None) -> dict[str, Any]:
    return {"type": "assistant", "error": error, "message": {"id": "m", "usage": {}}}


def test_usage_limit_with_its_reset_time(tmp_path: Path) -> None:
    r = _run(tmp_path, _window("rejected"), _failed("You've hit your 5-hour limit", 429))
    assert r.status == "error" and r.outage is not None
    assert (r.outage.kind, r.outage.counts) == ("usage_limit", False)
    assert r.outage.until == datetime.fromtimestamp(RESET, UTC)
    assert "5-hour limit" in r.outage.reason


@pytest.mark.parametrize(
    ("error", "code", "kind", "counts"),
    [
        ("authentication_failed", None, "auth", False),  # recorded: "Not logged in · Please run /login"
        (None, 401, "auth", False),
        ("server_error", None, "api", True),
        (None, 529, "api", True),
        ("rate_limit", None, "usage_limit", False),
    ],
)
def test_other_outages(tmp_path: Path, error: str | None, code: int | None, kind: str, counts: bool) -> None:
    r = _run(tmp_path, _says(error), _failed("x", code))
    assert r.outage is not None and (r.outage.kind, r.outage.counts) == (kind, counts)
    assert r.outage.until is None


def test_not_an_outage(tmp_path: Path) -> None:
    ok = {"type": "result", "subtype": "success", "result": "I hit your 5-hour limit, 429, not logged in"}
    assert _run(tmp_path, _window("rejected"), ok).outage is None  # went on with extra usage
    assert _run(tmp_path, _window("allowed"), _failed("bad request", 400)).outage is None
    turns = {"type": "result", "subtype": "error_max_turns", "is_error": True}
    assert _run(tmp_path, _says("server_error"), _says(None), turns).outage is None  # recovered


def test_claude_does_not_start(tmp_path: Path) -> None:
    r = ClaudeCodeRunner(binary="/no/such/claude").run(req(tmp_path))
    assert r.outage is not None and r.outage.kind == "claude" and r.outage.counts


# -- the orchestrator gives no verdict
class DownRunner:
    def __init__(self) -> None:
        self.down: OutageInfo | None = LIMIT
        self.up = FakeRunner()

    def run(self, r: AgentRequest, on_stream: Any = None) -> AgentResult:
        if self.down is not None:
            return AgentResult(status="error", outage=self.down)
        return self.up.run(r, on_stream)


def test_stage_raises_and_blames_nobody(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    s = make_services(tmp_path, cfg, runner=DownRunner())
    with pytest.raises(Outage):
        Orchestrator(cfg, s).run_stage(stage_job(F, "ba"))
    kinds = [e.kind for e in s.store.events.list()]
    assert ev.RUN_FINISHED in kinds
    assert not {ev.ESCALATED, ev.HANDOFF_INVALID, ev.RUN_RETRY} & set(kinds)
    assert s.store.human.requests() == []


def test_hooks_let_an_outage_through(tmp_path: Path) -> None:
    reg = HookRegistry()

    def down(*a: Any) -> Any:
        raise Outage(LIMIT)

    reg.add_plan_run(down)
    reg.add_after_agent(down)
    with pytest.raises(Outage):
        reg.run_plan_run(None, None)  # type: ignore[arg-type]
    with pytest.raises(Outage):
        reg.run_after_agent(None, None, None)  # type: ignore[arg-type]


# -- the queue waits
def _durable(tmp_path: Path, **kw: Any) -> tuple[FactoryConfig, Services, SqliteQueue]:
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "worktrees": False, "heartbeat_s": 0.05, "poll_s": 0.01},
        worker={"kind": "durable"},
    )
    s = make_services(tmp_path, cfg, **kw)
    assert isinstance(s.queue, SqliteQueue)
    return cfg, s, s.queue


def test_whole_queue_waits_for_the_reset_then_goes_on(tmp_path: Path) -> None:
    clock, runner = FakeClock(), DownRunner()
    until = clock.now() + timedelta(hours=2)
    runner.down = LIMIT.model_copy(update={"until": until})
    cfg, s, q = _durable(tmp_path, clock=clock, runner=runner)
    orch = Orchestrator(cfg, s)
    q.enqueue(qjob(F, "ba", id="J1"))
    q.enqueue(qjob("FEAT-002", "ba", id="J2"))
    assert s.worker.work(orch, once=True) == 1
    job = q.get("J1")
    assert job is not None and (job.state, job.attempts) == ("queued", 0)
    assert s.worker.work(orch, once=True) == 0  # J2 would hit the same wall
    (e,) = s.store.events.list(kind=ev.FACTORY_PAUSED)
    assert e.data["outage"] == "usage_limit"
    hold = HumanService(cfg, s).outage()
    assert hold is not None and hold["until"] == until + timedelta(minutes=1)
    status: Any = q.status()
    assert status["outage"]["kind"] == "usage_limit" and status["paused"] is False
    out = CliRunner().invoke(app, ["--config", str(_write(tmp_path)), "inbox"]).output
    assert "nothing waits for you" in out  # the CLI reads the real clock: this outage is long over

    clock.advance(2 * 3600 + 61)
    runner.down = None
    runner.up.add("ba", ho(F, "ba", "gate_spec", "needs_review"))
    assert q.hold() is None and s.worker.work(orch, once=True) == 1
    job = q.get("J1")
    assert job is not None and (job.state, job.attempts) == ("done", 1)
    assert {j.role for j in q.jobs(state="queued") if j.subject == F} == {"gate_spec"}


def _write(tmp_path: Path) -> Path:
    path = tmp_path / "factory.yaml"
    path.write_text(
        json.dumps(
            {
                "state_dir": str(tmp_path / "state"),
                "plugins": ["factory.queue"],
                "queue": {"kind": "sqlite", "worktrees": False},
                "projects": {"demo": {"repo_path": str(tmp_path / "repo"), "stack": "go"}},
            }
        )
    )
    return path


def test_inbox_shows_a_current_outage_and_resume_ends_it(tmp_path: Path) -> None:
    _, _, q = _durable(tmp_path, clock=FakeClock(datetime.now(UTC)))
    q.enqueue(qjob(F, "ba", id="J1"))
    assert q.lease("w", ["stage"], 60)
    q.postpone("J1", LIMIT, owner="w")
    conf = str(_write(tmp_path))
    out = CliRunner().invoke(app, ["--config", conf, "inbox"]).output
    assert "PAUSED until" in out and "5-hour limit" in out
    assert q.lease("w", ["stage"], 60) is None
    q.resume()
    assert q.lease("w", ["stage"], 60) is not None


def test_a_shorter_outage_does_not_shorten_the_wait(tmp_path: Path) -> None:
    clock = FakeClock()
    _, _, q = _durable(tmp_path, clock=clock)
    q.enqueue(qjob(F, "ba", id="J1"))
    q.enqueue(qjob("FEAT-002", "ba", id="J2"))
    a, b = q.lease("w1", ["stage"], 60), q.lease("w2", ["stage"], 60)
    assert a and b
    long = q.postpone(a.id, LIMIT.model_copy(update={"until": clock.now() + timedelta(hours=3)}), owner="w1")
    assert q.postpone(b.id, OutageInfo(kind="api", reason="529", counts=True), owner="w2") == long
    hold = q.hold()
    assert hold is not None and hold["kind"] == "usage_limit"


def test_lost_lease_is_not_requeued_twice(tmp_path: Path) -> None:
    _, _, q = _durable(tmp_path)
    q.enqueue(qjob(F, "ba", id="J1"))
    assert q.lease("w1", ["stage"], 60)
    q.postpone("J1", LIMIT, owner="someone-else")
    job = q.get("J1")
    assert job is not None and (job.state, job.lease_owner, job.attempts) == ("leased", "w1", 1)


def test_counted_outage_ends_with_a_human(tmp_path: Path) -> None:
    clock = FakeClock()
    cfg, s, q = _durable(tmp_path, clock=clock)

    def api_down(job: Job) -> StageResult:
        raise Outage(OutageInfo(kind="api", reason="500", counts=True))

    orch = StubOrch(s, cfg, api_down)
    q.enqueue(qjob(F, "ba", id="J1"))
    for _ in range(3):
        assert s.worker.work(orch, once=True) == 1
        clock.advance(3600)
    job = q.get("J1")
    assert job is not None and job.state == "dead"
    assert [r.cause for r in s.store.human.requests()] == ["dead"]


def test_simple_worker_waits_too(tmp_path: Path) -> None:
    clock, runner = FakeClock(), DownRunner()
    cfg = make_config(tmp_path)
    s = make_services(tmp_path, cfg, clock=clock, runner=runner)
    orch = Orchestrator(cfg, s)
    s.queue.enqueue(stage_job(F, "ba"))
    assert run_next(orch) == (True, None)
    assert run_next(orch) == (False, None)
    clock.advance(16 * 60)
    runner.down = None
    runner.up.add("ba", ho(F, "ba", "gate_spec", "needs_review"))
    leased, res = run_next(orch)
    assert leased and res is not None and res.status == "routed"


def test_unchecked_merge_reruns_qa_instead_of_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, s, q = _durable(tmp_path)
    worker: Any = s.worker

    def no_docker(*a: Any, **kw: Any) -> None:
        raise Outage(OutageInfo(kind="docker", reason="down", counts=True))

    monkeypatch.setattr(worker, "_worktrees", lambda orch: object())
    monkeypatch.setattr(worker, "_place", lambda mgr, project, job: job)
    monkeypatch.setattr(worker, "_run_stage", lambda orch, mgr, project, job, owner, fence: ok_result(job))
    monkeypatch.setattr(worker, "_after", no_docker)
    q.enqueue(qjob("T-001-01", "qa", id="J1"))
    orch = StubOrch(s, cfg, ok_result)
    assert worker.work(orch, once=True) == 1
    job = q.get("J1")
    assert job is not None and job.state == "queued"
    assert ev.FACTORY_PAUSED in orch.kinds() and ev.JOB_DONE not in orch.kinds()


# -- docker
def _sandbox(proc: FakeProc) -> DockerSandbox:
    return DockerSandbox(proc, SandboxConfig(kind="docker"), owner=lambda p: "1:1", host_env={})


DOWN = "failed to connect to the docker API at unix:///var/run/docker.sock"  # recorded; `docker run` exits 1


def test_docker_down_is_an_outage(tmp_path: Path) -> None:
    proc = FakeProc().on(["docker"], exit_code=1, stderr=DOWN)
    sb = _sandbox(proc)
    with pytest.raises(Outage) as before:
        sb.check()
    with pytest.raises(Outage) as during:
        sb.exec(ExecSpec(shell="pytest", cwd=tmp_path, image="python"))
    assert not before.value.info.counts and during.value.info.counts


def test_missing_image_is_an_outage(tmp_path: Path) -> None:
    err = "docker: Error response from daemon: No such image: factory-python:latest"
    proc = FakeProc().on(["docker", "run"], exit_code=125, stderr=err)
    with pytest.raises(Outage, match="No such image"):
        _sandbox(proc).exec(ExecSpec(shell="pytest", cwd=tmp_path, image="python"))


@pytest.mark.parametrize(("code", "err"), [(1, "1 failed"), (1, DOWN), (127, "sh: x: not found"), (125, "")])
def test_failing_code_cannot_pose_as_an_outage(tmp_path: Path, code: int, err: str) -> None:
    proc = FakeProc().on(["docker", "run"], exit_code=code, stderr=err)  # `docker version` still answers
    assert _sandbox(proc).exec(ExecSpec(shell="x", cwd=tmp_path, image="python")).exit_code == code


def test_docker_is_checked_before_the_agent_is_paid(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["factory.sandbox"], sandbox={"kind": "docker"})
    proc, runner = FakeProc().on(["docker"], exit_code=1, stderr=DOWN), FakeRunner()
    s = make_services(tmp_path, cfg, proc=proc, runner=runner)
    with pytest.raises(Outage):
        Orchestrator(cfg, s).run_stage(stage_job(F, "ba"))
    assert runner.calls == []
