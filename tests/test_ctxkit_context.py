"""CtxkitContext against a real (tiny) ctxkit project. Skipped when ctxkit is not installed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("ctxkit")

from factory.contexts.ctxkit import CtxkitContext
from factory.contexts.null import NullContext
from factory.handoff import synthetic_handoff
from factory.models import Finding, GateOutcome, Handoff, ProjectRef
from factory.store import Store
from tests.fakes import FakeClock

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
