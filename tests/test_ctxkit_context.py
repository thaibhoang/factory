"""CtxkitContext against a real (tiny) ctxkit project. Skipped when ctxkit is not installed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from factory import events as ev
from factory.contexts.ctxkit import CtxkitContext
from factory.contexts.null import NullContext
from factory.handoff import synthetic_handoff
from factory.human import HumanService
from factory.models import AgentRequest, AgentResult, Finding, GateOutcome, Handoff, ProjectRef
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeRunner
from factory.store import Store
from factory.worker import run_next
from tests.fakes import FakeClock, make_config, make_services
from tests.helpers import ho, stage_job

ctxkit = pytest.importorskip("ctxkit")

CTXKIT = str(Path(sys.executable).parent / "ctxkit")


def _run(cwd: Path, *args: str, stdin: str = "") -> None:
    subprocess.run(args, cwd=cwd, input=stdin, text=True, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _run(r, "git", "init", "-q", "-b", "main")
    _run(r, CTXKIT, "init", "--no-hooks")
    spec = (
        "## Context\nOwners log in.\n## Acceptance criteria\n- **AC1**: Given a phone, when OTP, then SMS.\n"
    )
    _run(r, CTXKIT, "write", "create", "feature", "--role", "ba", "--meta", '{"title": "Login"}', stdin=spec)
    _run(
        r,
        CTXKIT,
        "write",
        "create",
        "task:FEAT-001",
        "--role",
        "pm",
        "--meta",
        '{"title": "POST /otp", "acs": ["FEAT-001.AC1"]}',
    )
    return r


def test_ctxkit_context_delegates(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTX_ROLE", raising=False)
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    proj = ProjectRef(name="demo", repo_path=repo)

    pk = ctx.pack(proj, repo, "dev", "T-001-01", {"base": "ctx/FEAT-001"})
    assert pk.text and pk.tokens > 0 and pk.push is True
    assert pk.env == {"CTX_ROLE": "dev", "CTX_SUBJECT": "T-001-01", "CTX_BASE": "ctx/FEAT-001"}
    assert ctx.tasks(proj, repo, "FEAT-001") == {"T-001-01": "todo"}

    h = Handoff.model_validate(
        {
            "subject": "T-001-01",
            "from": "dev",
            "to": "gate_code",
            "status": "ready_for_review",
            "did": ["added handler"],
            "verify": {"cmd": "go test ./...", "result": "pass"},
        }
    )
    assert ctx.validate(proj, repo, h.model_copy(update={"to_role": "qa"}))
    assert ctx.validate(proj, repo, h) == []
    stored = ctx.submit_handoff(proj, repo, h)
    assert stored.id and ctx.route(proj, repo, stored) == "gate_code"
    latest = ctx.latest_handoff(proj, repo, "T-001-01")
    assert latest is not None and latest.id == stored.id and latest.status == "ready_for_review"
    assert ctx.tasks(proj, repo, "FEAT-001") == {"T-001-01": "review"}

    fail = GateOutcome(
        passed=False, findings=[Finding(id="V-build", sev="major", msg="build", source="verify")]
    )
    sys_h = ctx.submit_handoff(proj, repo, synthetic_handoff("T-001-01", "dev", [fail]))
    assert ctx.route(proj, repo, sys_h) == "dev"
    assert [f.id for f in ctx.findings(proj, repo, "T-001-01")] == ["T-001-01.V-build"]


def test_verify_feedback_reaches_ctxkit_pack(repo: Path, tmp_path: Path) -> None:
    """R5: verify findings live in the factory store; they come back as always-pushed `notes`."""
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    proj = ProjectRef(name="demo", repo_path=repo)
    fail = GateOutcome(
        passed=False,
        summary="go build: undefined Handle",
        findings=[
            Finding(id="V-build", sev="major", msg="internal/otp/h.go:3 undefined: Handle", source="verify")
        ],
    )
    ctx.submit_handoff(proj, repo, synthetic_handoff("T-001-01", "dev", [fail]))
    pk = ctx.pack(proj, repo, "dev", "T-001-01", {})
    assert "T-001-01.V-build" in pk.notes and "undefined: Handle" in pk.notes
    assert pk.allowed_tools == ("mcp__ctxkit",)


T = "T-001-01"


class StoringRunner:
    """Plays a dev agent that calls ctx_handoff (stores the note in ctxkit) and prints no handoff block."""

    def run(self, req: AgentRequest, on_stream: Any = None) -> AgentResult:
        note = {
            "subject": T,
            "from": "dev",
            "to": "gate_code",
            "status": "ready_for_review",
            "did": ["fixed the build"],
            "verify": {"cmd": "go test ./...", "result": "pass"},
        }
        res = ctxkit.Project.open(req.cwd).handoff(note)
        assert res.ok, res.errors
        return AgentResult(status="ok", final_text="handoff stored via ctx_handoff", subtype="success")


def test_R9_agent_stored_handoff_closes_verify_findings(repo: Path, tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    clock = FakeClock()
    ctx = CtxkitContext(NullContext(store.context, clock))
    o = Orchestrator(
        cfg, make_services(tmp_path, cfg, store=store, clock=clock, context=ctx, runner=StoringRunner())
    )
    o.s.hooks.add_after_agent(lambda c, r, h: GateOutcome(passed=True))  # this run's build is green
    proj = cfg.project("demo")

    fail = GateOutcome(passed=False, findings=[Finding(id="V-build", sev="major", msg="undefined: Handle")])
    ctx.submit_handoff(proj, repo, synthetic_handoff(T, "dev", [fail]))  # previous dev run failed verify

    res = o.run_stage(stage_job(T, "dev"))  # this run passes after_agent (no hooks) and stores via ctxkit
    assert res.next_role == "gate_code", res
    notes = ctx.pack(proj, repo, "gate_code", T, {}).notes
    assert notes == "", notes  # gate_code is told 'Factory checks failed — fix these first'


def test_task_meta_from_ctxkit(repo: Path, tmp_path: Path) -> None:
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    proj = ProjectRef(name="demo", repo_path=repo)
    assert ctx.task_meta(proj, repo, "T-001-01")["acs"] == ["FEAT-001.AC1"]
    assert ctx.task_meta(proj, repo, "T-001-99") == {}


def test_ba_pack_for_a_feature_not_written_yet(repo: Path, tmp_path: Path) -> None:
    """The first ba stage of a new feature: ctxkit does not know the subject yet; the pack is built from the
    request (q) without a subject and pushed in the prompt."""
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    proj = ProjectRef(name="demo", repo_path=repo)
    pk = ctx.pack(proj, repo, "ba", "FEAT-002", {"instructions": "Owners reset their password via OTP"})
    assert pk.text and pk.push is True
    assert pk.env["CTX_SUBJECT"] == "FEAT-002"
    with pytest.raises(Exception, match="unknown"):
        ctx.pack(proj, repo, "dev", "T-009-01", {})


def test_task_cards_declared_in_the_pm_handoff_become_ctxkit_tasks(tmp_path: Path) -> None:
    """pm may declare its cards in `tasks:` instead of writing ctxkit task files: fan-out materializes them
    (ids in order), packs for the tasks work, and `after`/`labels` come from the handoff card."""
    r = tmp_path / "repo2"
    r.mkdir()
    _run(r, "git", "init", "-q", "-b", "main")
    _run(r, CTXKIT, "init", "--no-hooks")
    spec = "## Context\nx\n## Acceptance criteria\n- **AC1**: a\n- **AC2**: b\n"
    _run(r, CTXKIT, "write", "create", "feature", "--role", "ba", "--meta", '{"title": "F"}', stdin=spec)
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    proj = ProjectRef(name="demo", repo_path=r)
    h = Handoff.model_validate(
        {
            "subject": "FEAT-001",
            "from": "pm",
            "to": "gate_plan",
            "status": "needs_review",
            "did": ["split"],
            "tasks": [
                {"id": "T-001-01", "title": "one", "acs": ["AC1"], "code": ["a.rb"]},
                {
                    "id": "T-001-02",
                    "title": "two",
                    "acs": ["AC2"],
                    "code": ["b.rb"],
                    "after": ["T-001-01"],
                    "labels": ["trivial"],
                },
            ],
        }
    )
    ctx.submit_handoff(proj, r, h)
    assert ctx.tasks(proj, r, "FEAT-001") == {"T-001-01": "todo", "T-001-02": "todo"}
    assert ctx.tasks(proj, r, "FEAT-001") == {"T-001-01": "todo", "T-001-02": "todo"}  # idempotent
    meta = ctx.task_meta(proj, r, "T-001-02")
    assert meta["after"] == ["T-001-01"] and meta["labels"] == ["trivial"]
    assert meta["acs"] == ["FEAT-001.AC2"]
    assert ctx.pack(proj, r, "dev", "T-001-02", {}).tokens > 0


def test_reset_rounds_after_a_human_answer(repo: Path, tmp_path: Path) -> None:
    """ctxkit keeps its own round count: an answered escalation must not route to the human again."""
    store = Store.open(tmp_path / "f.db")
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    proj = ProjectRef(name="demo", repo_path=repo)

    def submit(frm: str, to: str, status: str, **kw: Any) -> str:
        note = {"subject": "FEAT-001", "from": frm, "to": to, "status": status, "did": ["x"], **kw}
        return ctx.route(proj, repo, ctx.submit_handoff(proj, repo, Handoff.model_validate(note)))

    finding = {"id": "F1", "sev": "major", "ref": "FEAT-001.AC1", "msg": "vague"}
    submit("ba", "gate_spec", "needs_review")
    assert submit("gate_spec", "ba", "changes_requested", findings=[finding]) == "ba"
    submit("ba", "gate_spec", "needs_review", resolves=["F1"])
    submit("gate_spec", "ba", "changes_requested")
    submit("ba", "gate_spec", "needs_review", resolves=["F1"])
    assert submit("gate_spec", "ba", "changes_requested") == "human"
    ctx.reset_rounds(proj, repo, "FEAT-001")
    assert submit("ba", "gate_spec", "needs_review", resolves=["F1"]) == "gate_spec"


def test_ctxkit_pm_is_not_offered_done_and_opens_no_ready_request(repo: Path, tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    clock = FakeClock()
    ctx = CtxkitContext(NullContext(store.context, clock))
    runner = FakeRunner().add("pm", *[ho("FEAT-001", "pm", "human", "done")] * 2, subject="FEAT-001")
    o = Orchestrator(cfg, make_services(tmp_path, cfg, store=store, clock=clock, context=ctx, runner=runner))

    res = o.run_stage(stage_job("FEAT-001", "pm"))  # `done` is invalid here: one fix-up run, then escalated
    assert res.status == "escalated"
    assert "needs_human." in runner.calls[0].prompt and "needs_human, done" not in runner.calls[0].prompt
    assert "done, needs_human" not in runner.calls[0].prompt
    assert not store.events.list(kind=ev.FEATURE_READY)
    assert [r.cause for r in store.human.requests(state=None)] == ["no_handoff"]


class SpecWriter(FakeRunner):
    """Scripted agents; the ba also writes its spec with the ctxkit CLI, as the real one does."""

    def run(self, req: AgentRequest, on_stream: Any = None) -> AgentResult:
        if req.role == "ba" and not list(req.cwd.glob(f"**/{req.subject}*.md")):
            spec = "## Context\nx\n## Acceptance criteria\n- **AC1**: a\n"
            meta = '{"title": "Lock"}'
            args = ["write", "create", f"feature:{req.subject}", "--role", "ba", "--meta", meta]
            _run(req.cwd, CTXKIT, *args, stdin=spec)
        return super().run(req, on_stream)


def test_a_feature_with_every_human_stop_under_ctxkit(repo: Path, tmp_path: Path) -> None:
    """submit, change the spec, approve, answer a question, build, end. ctxkit has no `done`: the end shows
    up as a question from pm instead of a ready request."""
    project = {"repo_path": str(repo), "stack": "go", "approve_spec": True}
    cfg = make_config(tmp_path, projects={"demo": project})  # simple queue: no merge step before the join
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    clock = FakeClock()
    ctx = CtxkitContext(NullContext(store.context, clock))
    runner = SpecWriter()
    o = Orchestrator(cfg, make_services(tmp_path, cfg, store=store, clock=clock, context=ctx, runner=runner))
    svc = HumanService(cfg, o.s)
    f, _ = svc.submit("demo", "Lock an account after 5 wrong codes")
    assert f == "FEAT-002"  # FEAT-001 exists in the repo
    review, ok = ho(f, "ba", "gate_spec", "needs_review"), ho(f, "gate_spec", "pm", "approved")
    runner.add("ba", review, review, subject=f).add("gate_spec", ok, ok, subject=f)
    runner.add("pm", ho(f, "pm", "human", "needs_human", open=["how long?"]), subject=f)
    t, green = "T-002-01", {"cmd": "go test", "result": "pass"}
    card = {"id": t, "title": "lock", "acs": ["AC1"], "code": ["a.go"]}
    no_card = ho(f, "pm", "dev", "ready_for_dev")  # invalid: sent back once, then the card is there
    runner.add("pm", no_card, ho(f, "pm", "dev", "ready_for_dev", tasks=[card]), subject=f)
    runner.add("dev", ho(t, "dev", "gate_code", "ready_for_review", verify=green), subject=t)
    runner.add("gate_code", ho(t, "gate_code", "qa", "approved"), subject=t)
    runner.add("qa", ho(t, "qa", "pm", "done", verify=green), subject=t)
    runner.add("pm", ho(f, "pm", "human", "needs_human", open=["ready to merge"]), subject=f)

    def until_human() -> Any:
        while run_next(o)[0]:
            pass
        (r,) = svc.inbox()
        return r

    r = until_human()
    assert (r.cause, r.role) == ("approve_spec", "gate_spec")
    svc.answer(r.id, "also by IP")
    r = until_human()
    assert r.cause == "approve_spec" and "also by IP" in runner.calls[2].prompt
    svc.approve(r.id)
    r = until_human()
    assert (r.cause, r.data["questions"]) == ("needs_human", ["how long?"])
    svc.answer(r.id, "15 minutes")
    r = until_human()
    assert (r.cause, r.role, r.data["questions"]) == ("needs_human", "pm", ["ready to merge"])
    assert [c.role for c in runner.calls][-5:] == ["pm", "dev", "gate_code", "qa", "pm"]
    assert "15 minutes" in runner.calls[-4].prompt  # dev knows the decision
    svc.dismiss(r.id, "merged")
    assert svc.inbox() == [] and run_next(o) == (False, None)


def test_a_stored_handoff_to_dev_without_tasks_asks_the_human(tmp_path: Path) -> None:
    """The real agents store their handoff with `ctx_handoff`, past the factory's validation."""
    r = tmp_path / "repo2"
    r.mkdir()
    _run(r, "git", "init", "-q", "-b", "main")
    _run(r, CTXKIT, "init", "--no-hooks")
    spec = "## Context\nx\n## Acceptance criteria\n- **AC1**: a\n"
    _run(r, CTXKIT, "write", "create", "feature", "--role", "ba", "--meta", '{"title": "F"}', stdin=spec)
    cfg = make_config(tmp_path, projects={"demo": {"repo_path": str(r), "approve_spec": False}})
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    ctx = CtxkitContext(NullContext(store.context, FakeClock()))
    note = {"subject": "FEAT-001", "from": "pm", "to": "dev", "status": "ready_for_dev", "did": ["x"]}

    class Stores(FakeRunner):
        def run(self, req: AgentRequest, on_stream: Any = None) -> AgentResult:
            assert ctx._proj(req.cwd).handoff(note).ok
            return super().run(req, on_stream)

    runner = Stores().add("pm", "done", subject="FEAT-001")
    o = Orchestrator(cfg, make_services(tmp_path, cfg, store=store, context=ctx, runner=runner))
    assert o.run_stage(stage_job("FEAT-001", "pm")).status == "escalated"
    (q,) = store.human.requests()
    assert (q.cause, q.role) == ("needs_human", "pm") and "without any task" in q.data["questions"][0]
