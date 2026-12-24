"""Humans in the loop: submit, the inbox, answers that resume the work (C1-C4)."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import events as ev
from factory.cli import app
from factory.config import FactoryConfig
from factory.human import HumanError, HumanService
from factory.models import AgentRequest, AgentResult, Finding, GateOutcome, Handoff, HumanRequest, Usage
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeRunner
from factory.services import Services
from factory.worker import run_next
from tests.fakes import FakeProc, make_config, make_services
from tests.helpers import ho

F = "FEAT-001"
QUEUE = {"kind": "sqlite", "worktrees": False}


class Script:
    """Agent replies in order; records the prompts."""

    def __init__(self, *texts: str, cost: float = 0.0) -> None:
        self.texts, self.cost = list(texts), cost
        self.reqs: list[AgentRequest] = []

    def run(self, req: AgentRequest, on_stream: Any = None) -> AgentResult:
        self.reqs.append(req)
        return AgentResult(status="ok", final_text=self.texts.pop(0), usage=Usage(cost_usd=self.cost))


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Any]:
    opened: list[Services] = []

    def make(runner: Any, **user: Any) -> tuple[HumanService, Orchestrator]:
        user.setdefault("plugins", ["factory.queue"])
        cfg: FactoryConfig = make_config(tmp_path, queue=QUEUE, **user)
        s = make_services(tmp_path, cfg, runner=runner)
        opened.append(s)
        return HumanService(cfg, s), Orchestrator(cfg, s)

    yield make
    for s in opened:
        s.store.close()


def only(svc: HumanService) -> HumanRequest:
    (r,) = svc.inbox()
    return r


def test_submit_question_answer_reaches_later_stages(env: Any) -> None:
    run = Script(
        ho(F, "ba", "human", "needs_human", open=["OTP or password?"]),
        ho(F, "ba", "gate_spec", "needs_review"),
        ho(F, "gate_spec", "pm", "approved"),
    )
    svc, orch = env(run)
    fid, job = svc.submit("demo", "Owners log in", by="thai")
    assert (fid, job.role) == (F, "ba")
    run_next(orch)
    assert run_next(orch) == (False, None)  # stopped: nothing is queued
    r = only(svc)
    assert (r.subject, r.role, r.cause, r.questions) == (F, "ba", "needs_human", ["OTP or password?"])
    d = svc.details(r.id[-6:])
    assert d["feature_request"] == "Owners log in" and d["handoff"]["status"] == "needs_human"

    with pytest.raises(HumanError, match="write an answer"):
        svc.answer(r.id)
    nxt = svc.answer(r.id, "OTP by SMS", by="thai")
    assert nxt.role == "ba" and svc.inbox() == []
    with pytest.raises(HumanError, match="already closed"):
        svc.answer(r.id, "again")
    run_next(orch)
    run_next(orch)
    assert "OTP by SMS" not in run.reqs[0].prompt
    assert "Owners log in" in run.reqs[1].prompt and "OTP by SMS" in run.reqs[1].prompt
    assert "## Original request\nOwners log in" in run.reqs[2].prompt and "OTP by SMS" in run.reqs[2].prompt


def test_answers_on_a_feature_reach_its_tasks_only(env: Any) -> None:
    svc, orch = env(Script(ho(F, "ba", "human", "needs_human", open=["colour?"])))
    svc.submit("demo", "x")
    run_next(orch)
    svc.answer(only(svc).id, "blue")
    repo = orch.s.store.human
    assert [a.answer for a in repo.answers("demo", "T-001-02")] == ["blue"]
    assert repo.answers("demo", "T-002-01") == [] and repo.answers("other", F) == []


def test_parallel_submits_get_distinct_ids(env: Any) -> None:
    svc, _ = env(FakeRunner())
    with ThreadPoolExecutor(8) as ex:
        ids = list(ex.map(lambda i: svc.submit("demo", f"r{i}")[0], range(16)))
    assert sorted(ids) == [f"FEAT-{i:03d}" for i in range(1, 17)]


def test_submit_skips_ids_used_in_the_repo(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["factory.queue"], queue=QUEUE)
    proc = FakeProc().on(["git", "for-each-ref"], stdout="refs/heads/ctx/FEAT-011\nrefs/heads/ctx/T-040-01\n")
    svc = HumanService(cfg, make_services(tmp_path, cfg, proc=proc))
    assert svc.submit("demo", "a")[0] == "FEAT-012"
    doc = tmp_path / "repo/.ctx/product/FEAT-020-login.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("x")
    assert svc.submit("demo", "b")[0] == "FEAT-021"
    with pytest.raises(HumanError, match="empty"):
        svc.submit("demo", "  ")


def test_rounds_resume_goes_to_the_author_and_does_not_stop_again(env: Any) -> None:
    finding = [{"id": "F1", "sev": "major", "msg": "vague"}]
    again = [{"id": f"{F}.F1", "sev": "major", "msg": "vague"}]
    review = ho(F, "ba", "gate_spec", "needs_review")
    run = Script(
        review,
        ho(F, "gate_spec", "ba", "changes_requested", findings=finding),
        review,
        ho(F, "gate_spec", "ba", "changes_requested", findings=again),
        review,
        ho(F, "gate_spec", "ba", "changes_requested", findings=again),
        review,
        ho(F, "gate_spec", "pm", "approved"),
    )
    svc, orch = env(run)
    svc.submit("demo", "x")
    for _ in range(6):
        run_next(orch)
    r = only(svc)
    assert (r.cause, r.role) == ("rounds", "gate_spec")
    job = svc.answer(r.id, "Use the wording of AC1")
    assert job.role == "ba"
    _, res = run_next(orch)
    assert res is not None and res.next_role == "gate_spec"  # not "human" again for the old rounds
    _, res = run_next(orch)
    assert res is not None and res.next_role == "pm"


def test_verify_rounds_resume_at_the_same_author(env: Any) -> None:
    T = "T-001-01"
    ready = ho(T, "dev", "gate_code", "ready_for_review", verify={"cmd": "t", "result": "pass"})
    svc, orch = env(Script(*[ready] * 4))
    bad = [True]
    fail = GateOutcome(passed=False, findings=[Finding(id="V-build", sev="major", msg="b", source="verify")])
    orch.s.hooks.add_after_agent(lambda c, r, h: fail if bad[0] else GateOutcome(passed=True))
    svc._enqueue("demo", T, "dev", {"labels": {"a": "1"}, "instructions": "do it"}, "k")
    for _ in range(3):
        run_next(orch)
    r = only(svc)
    assert r.cause == "rounds"
    job = svc.answer(r.id, "the build tag is wrong")
    assert job.role == "dev" and job.payload["labels"] == {"a": "1"}
    bad[0] = False
    _, res = run_next(orch)
    assert res is not None and res.next_role == "gate_code"


def test_budget_denied_then_topped_up(env: Any) -> None:
    cost = {"budget": {"per_feature_usd": 1.0}}
    run = Script(ho(F, "ba", "gate_spec", "needs_review"), ho(F, "gate_spec", "pm", "approved"), cost=1.5)
    svc, orch = env(run, plugins=["factory.queue", "factory.cost"], cost=cost)
    svc.submit("demo", "x")
    run_next(orch)
    run_next(orch)
    r = only(svc)
    assert (r.cause, r.role) == ("denied", "gate_spec")
    with pytest.raises(HumanError, match="positive"):
        svc.answer(r.id, add_budget=-1)
    assert only(svc).id == r.id  # a refused answer leaves the request open
    svc.answer(r.id, add_budget=2)
    _, res = run_next(orch)
    assert res is not None and res.next_role == "pm"
    assert run.reqs[-1].max_cost_usd is not None and run.reqs[-1].max_cost_usd <= 1.5


def test_dead_job_is_a_request_and_can_be_retried(env: Any) -> None:
    svc, orch = env(FakeRunner())
    q = orch.s.queue
    fid, job = svc.submit("demo", "x")
    for _ in range(job.max_attempts):
        orch.s.clock.advance(10_000)
        got = q.lease("w", ["stage"], 60)
        q.fail(got.id, "boom", retry=True, owner="w")
    r = only(svc)
    assert (r.cause, r.reason, r.subject) == ("dead", "boom", fid)
    nxt = svc.answer(r.id)
    assert nxt.id != job.id and nxt.role == "ba" and nxt.payload["instructions"] == "x"


def test_same_job_escalating_twice_is_one_request(env: Any) -> None:
    svc, orch = env(FakeRunner())
    for reason in ("first", "second"):
        orch.emit(ev.ESCALATED, project="demo", subject=F, job_id="J1", cause="merge", reason=reason)
    r = only(svc)
    assert r.reason == "second"
    svc.dismiss(r.id, "merged by hand")
    assert svc.inbox() == []
    orch.emit(ev.ESCALATED, project="demo", subject=F, role="qa", job_id="J1", cause="merge", reason="third")
    assert only(svc).reason == "third"  # a closed one does not swallow a new problem


def test_failed_resume_keeps_the_request(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, orch = env(Script(ho(F, "ba", "human", "needs_human", open=["?"])))
    svc.submit("demo", "x")
    run_next(orch)
    r = only(svc)

    def boom(*a: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(orch.s.context, "reset_rounds", boom)
    with pytest.raises(RuntimeError):
        svc.answer(r.id, "yes")
    assert only(svc).id == r.id


def test_cli_round_trip(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    doc = {
        "state_dir": "./state",
        "plugins": ["factory.queue"],
        "queue": QUEUE,
        "projects": {"demo": {"repo_path": "./repo", "stack": "go"}},
    }
    conf = tmp_path / "factory.yaml"
    conf.write_text(yaml.safe_dump(doc))

    def cli(*args: str, code: int = 0) -> str:
        res = CliRunner().invoke(app, ["--config", str(conf), *args])
        assert res.exit_code == code, res.output
        return res.output

    assert "nothing waits" in cli("inbox")
    assert "FEAT-001 queued" in cli("submit", "demo", "Đăng nhập OTP")
    cli("submit", "nope", "x", code=2)
    from factory.store import Store
    from tests.fakes import FakeClock

    store = Store.open(tmp_path / "state/factory.db")
    from factory.hooks import HookRegistry
    from factory.models import Event
    from factory.sinks import StoreEventSink

    data = {"cause": "needs_human", "reason": "r", "questions": ["Màu gì?"]}
    StoreEventSink(store, HookRegistry()).emit(
        Event(
            id="E0ABCDEF",
            ts=FakeClock().now(),
            kind=ev.ESCALATED,
            project="demo",
            subject=F,
            role="ba",
            data=data,
        )
    )
    store.close()
    assert "ABCDEF" in cli("inbox") and "Màu gì?" in cli("inbox")
    assert "Đăng nhập OTP" in cli("show", "ABCDEF")
    cli("answer", "ABCDEF", code=2)
    assert "FEAT-001 resumes at ba" in cli("answer", "ABCDEF", "xanh")
    cli("answer", "ZZZZZZ", "x", code=2)
    assert "nothing waits" in cli("inbox")


def test_dev_may_resolve_the_verify_findings_its_green_run_closed(env: Any) -> None:
    """A passing run closes the check findings before its handoff is stored; naming them in `resolves` (as the
    prompt asks) must not get that handoff rejected. An unknown id still does."""
    T = "T-001-01"
    ok = {"verify": {"cmd": "t", "result": "pass"}}
    done = ho(T, "dev", "gate_code", "ready_for_review", resolves=[f"{T}.V-build"], **ok)
    svc, orch = env(Script(ho(T, "dev", "gate_code", "ready_for_review", **ok), done))
    fail = GateOutcome(passed=False, findings=[Finding(id="V-build", sev="major", msg="b", source="verify")])
    results = [fail, GateOutcome(passed=True)]
    orch.s.hooks.add_after_agent(lambda c, r, h: results.pop(0))
    svc._enqueue("demo", T, "dev", {}, "k")
    run_next(orch)
    _, res = run_next(orch)
    assert res is not None and res.next_role == "gate_code" and svc.inbox() == []
    bad = Handoff.model_validate(
        {
            "subject": T,
            "from": "dev",
            "to": "gate_code",
            "status": "ready_for_review",
            "resolves": ["F9"],
            **ok,
        }
    )
    project = orch.cfg.project("demo")
    assert any("F9" in e for e in orch.s.context.validate(project, project.repo_path, bad))


def test_cli_works_without_a_login_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_user() -> str:
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr("factory.cli.getuser", no_user)
    test_cli_round_trip(tmp_path)
