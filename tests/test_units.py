"""Unit tests: MemoryQueue, handoff parsing/validation, NullContext packs and tasks, GitCli, ids."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory.contexts.null import NullContext
from factory.handoff import parse_handoff, synthetic_handoff, validate_native
from factory.ids import new_id
from factory.memqueue import MemoryQueue
from factory.models import Finding, GateOutcome, Handoff, Job, ProjectRef
from factory.ports import HandoffError
from factory.store import Store
from factory.system import GitCli, LocalSandbox, SubprocessProc
from tests.fakes import FakeClock, FakeProc
from tests.helpers import ho

# -- MemoryQueue


def _job(i: str, **kw: object) -> Job:
    return Job(id=i, project="p", subject="FEAT-001", role="ba", **kw)  # type: ignore[arg-type]


def test_queue_idempotency_priority_and_not_before() -> None:
    clock = FakeClock()
    q = MemoryQueue(clock)
    a = q.enqueue(_job("A", idempotency_key="k"))
    assert q.enqueue(_job("B", idempotency_key="k")).id == a.id
    q.enqueue(_job("C", priority=5))
    q.enqueue(_job("D", priority=9, not_before=clock.t.replace(year=2030)))
    assert q.lease("w", ["stage"], 60).id == "C"  # type: ignore[union-attr]
    assert q.lease("w", ["stage"], 60).id == "A"  # type: ignore[union-attr]
    assert q.lease("w", ["stage"], 60) is None
    assert q.lease("w", ["other"], 60) is None


def test_queue_lease_expiry_and_fail_retry_dead() -> None:
    clock = FakeClock()
    q = MemoryQueue(clock)
    q.enqueue(_job("A", max_attempts=2))
    j = q.lease("w1", ["stage"], 10)
    assert j is not None and j.attempts == 1 and q.lease("w2", ["stage"], 10) is None
    clock.advance(11)
    j = q.lease("w2", ["stage"], 10)  # expired lease is re-leased
    assert j is not None and j.lease_owner == "w2" and j.attempts == 2
    q.fail("A", "boom", retry=True)
    assert q.get("A").state == "dead" and q.get("A").last_error == "boom"
    q.enqueue(_job("B"))
    q.lease("w", ["stage"], 10)
    q.fail("B", "x", retry=True)
    assert q.get("B").state == "queued" and q.lease("w", ["stage"], 10) is None  # backoff
    clock.advance(10)
    assert q.lease("w", ["stage"], 10) is not None
    q.complete("B")
    assert q.get("B").state == "done"


# -- handoff


def test_parse_last_block_and_ctx_alias() -> None:
    text = "draft:\n```handoff\nsubject: X\n```\nfinal:\n" + ho(
        "T-001-01", "dev", "gate_code", "ready_for_review"
    )
    h, errs = parse_handoff(text)
    assert errs == [] and h is not None and h.subject == "T-001-01" and h.from_role == "dev"
    h2, _ = parse_handoff(text.replace("```handoff", "```ctx-handoff"))
    assert h2 == h


@pytest.mark.parametrize(
    "text,needle",
    [
        ("no block", "no ```handoff"),
        ("```handoff\n: : [\n```", "not valid YAML"),
        ("```handoff\n- a\n```", "mapping"),
        ("```handoff\nsubject: X\nfrom: dev\n```", "to"),
    ],
)
def test_parse_errors(text: str, needle: str) -> None:
    h, errs = parse_handoff(text)
    assert h is None and any(needle in e for e in errs)


def test_agent_cannot_set_id() -> None:
    h, _ = parse_handoff(ho("T-001-01", "dev", "gate_code", "ready_for_review", id="H-evil"))
    assert h is not None and h.id is None


def _h(**kw: object) -> Handoff:
    base: dict[str, object] = {
        "subject": "T-001-01",
        "from": "dev",
        "to": "gate_code",
        "status": "ready_for_review",
    }
    base.update(kw)
    return Handoff.model_validate(base)


def test_validate_native_rules() -> None:
    assert validate_native(_h()) == []
    assert any("to must be gate_code" in e for e in validate_native(_h(to="qa")))
    assert any("not allowed" in e for e in validate_native(_h(status="approved")))
    assert any("did" in e for e in validate_native(_h(did=["x"] * 6)))
    assert any("findings only" in e for e in validate_native(_h(findings=[{"sev": "major", "msg": "m"}])))
    assert any("too long" in e for e in validate_native(_h(next="word " * 400)))
    gp = _h(**{"from": "gate_plan", "to": "tech", "status": "changes_requested"})
    assert validate_native(gp, reviewed_from="tech") == []
    assert validate_native(_h(status="needs_human", to="human")) == []


def test_synthetic_handoff_ids_are_stable() -> None:
    o = GateOutcome(passed=False, summary="tests failed", findings=[Finding(sev="major", msg="TestX failed")])
    a = synthetic_handoff("T-001-01", "dev", [o, GateOutcome(passed=True)])
    b = synthetic_handoff("T-001-01", "dev", [o])
    assert a.findings[0].id == b.findings[0].id and a.findings[0].id.startswith("T-001-01.V-")
    assert a.from_role == "system" and a.to_role == "dev" and a.status == "verify_failed"
    assert a.findings[0].source == "verify" and validate_native(a) == []


# -- NullContext


@pytest.fixture
def nctx(tmp_path: Path) -> tuple[NullContext, ProjectRef]:
    store = Store.open(tmp_path / "f.db")
    return NullContext(store.context, FakeClock(), pack_budget_tokens=200), ProjectRef(
        name="p", repo_path=tmp_path
    )


def test_pack_files_budget_and_traversal(nctx: tuple[NullContext, ProjectRef], tmp_path: Path) -> None:
    ctx, proj = nctx
    (tmp_path / "a.go").write_text("package a\n" * 200)
    (tmp_path.parent / "secret.txt").write_text("TOPSECRET")
    pk = ctx.pack(proj, tmp_path, "dev", "T-001-01", {"files": ["../secret.txt", "a.go", "missing.go"]})
    assert "TOPSECRET" not in pk.text and "## File a.go" in pk.text and "[truncated]" in pk.text
    assert pk.push and not pk.overflow and pk.tokens <= 230 and len(pk.hash) == 16


def test_pack_includes_latest_feature_handoff_and_open_findings(
    nctx: tuple[NullContext, ProjectRef], tmp_path: Path
) -> None:
    ctx, proj = nctx
    ctx.submit_handoff(
        proj,
        tmp_path,
        _h(
            subject="FEAT-001",
            **{"from": "tech", "to": "gate_plan", "status": "needs_review"},
            refs=["T-001-01"],
        ),
    )
    pk = ctx.pack(proj, tmp_path, "dev", "T-001-01", {})
    assert "H-FEAT-001-01" in pk.text and "T-001-01" in pk.text
    gate = _h(
        **{"from": "gate_code", "to": "dev", "status": "changes_requested"},
        findings=[{"id": "F1", "sev": "major", "msg": "no test"}],
    )
    ctx.submit_handoff(proj, tmp_path, gate)
    pk = ctx.pack(proj, tmp_path, "dev", "T-001-01", {})
    assert "T-001-01.F1 [major]" in pk.text
    assert ctx.tasks(proj, tmp_path, "FEAT-001") == {"T-001-01": "doing"}


def test_submit_rejects_invalid_and_unknown_resolves(
    nctx: tuple[NullContext, ProjectRef], tmp_path: Path
) -> None:
    ctx, proj = nctx
    with pytest.raises(HandoffError):
        ctx.submit_handoff(proj, tmp_path, _h(to="qa"))
    with pytest.raises(HandoffError, match="no open finding F9"):
        ctx.submit_handoff(proj, tmp_path, _h(resolves=["F9"]))
    h = ctx.submit_handoff(proj, tmp_path, _h())
    assert h.id == "H-T-001-01-01" and h.created is not None
    assert ctx.route(proj, tmp_path, h) == "gate_code"
    assert ctx.route(proj, tmp_path, _h(open=["which API?"])) == "pm"


# -- GitCli / LocalSandbox (real local git and bash; fast)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_gitcli_diff_includes_untracked(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("one\n")
    g = GitCli(SubprocessProc())
    base = g.commit_all(tmp_path, "init")
    assert base and g.rev_parse(tmp_path, "HEAD") == base and g.current_branch(tmp_path) == "main"
    (tmp_path / "a.txt").write_text("two\n")
    (tmp_path / "new.txt").write_text("fresh\n")
    assert g.changed_files(tmp_path, base) == ["a.txt", "new.txt"]
    d = g.diff(tmp_path, base)
    assert "+two" in d and "+fresh" in d
    assert g.commit_all(tmp_path, "c2") is not None and g.commit_all(tmp_path, "noop") is None


def test_local_sandbox_and_proc(tmp_path: Path) -> None:
    from factory.models import ExecSpec

    sb = LocalSandbox(SubprocessProc())
    r = sb.exec(ExecSpec(shell="echo $FOO", cwd=tmp_path, env={"FOO": "bar"}))
    assert r.exit_code == 0 and r.stdout.strip() == "bar"
    r = sb.exec(ExecSpec(argv=("sleep", "5"), cwd=tmp_path, timeout_s=0.2))
    assert r.timed_out
    with pytest.raises(ValueError):
        sb.exec(ExecSpec(cwd=tmp_path))
    fp = FakeProc().on(["go", "test"], exit_code=1, stdout="FAIL")
    assert LocalSandbox(fp).exec(ExecSpec(argv=("go", "test", "./..."), cwd=tmp_path)).stdout == "FAIL"
    assert SubprocessProc().run(["definitely-not-a-binary"], cwd=tmp_path).exit_code == 127


def test_ids_sortable_and_unique() -> None:
    clock = FakeClock()
    a, b = new_id("R", clock.now()), new_id("R", clock.now().replace(year=2027))
    assert a < b and len(a) == 27 and len({new_id() for _ in range(1000)}) == 1000


def _plan(subject: str, frm: str = "pm", **extra: Any) -> Handoff:
    h, errs = parse_handoff(ho(subject, frm, "tech" if frm == "pm" else "pm",
                               "ready_for_plan" if frm == "pm" else "plan_ready", **extra))  # fmt: skip
    assert h is not None, errs
    return h


def test_null_context_task_cards_from_the_pm_handoff(
    nctx: tuple[NullContext, ProjectRef], tmp_path: Path
) -> None:
    ctx, proj = nctx
    cards = [
        {"id": "T-012-01", "title": "a", "acs": ["AC1"], "code": ["a.go"], "labels": ["trivial"]},
        {"id": "T-012-02", "code": ["b.go"], "after": ["T-012-01"], "unknown_key": 1},
    ]
    h = _plan("FEAT-012", tasks=cards)
    assert ctx.validate(proj, tmp_path, h) == []
    ctx.submit_handoff(proj, tmp_path, h)
    assert ctx.task_meta(proj, tmp_path, "T-012-01") == {
        "title": "a", "acs": ["AC1"], "code": ["a.go"], "after": [], "labels": ["trivial"]
    }
    assert ctx.task_meta(proj, tmp_path, "T-012-02")["after"] == ["T-012-01"]
    assert ctx.task_meta(proj, tmp_path, "T-012-09") == {}
    assert ctx.tasks(proj, tmp_path, "FEAT-012") == {"T-012-01": "todo", "T-012-02": "todo"}
    # a later card for the same task wins
    later = _plan("FEAT-012", "tech", tasks=[{"id": "T-012-01", "code": ["c.go"]}])
    ctx.submit_handoff(proj, tmp_path, later)
    assert ctx.task_meta(proj, tmp_path, "T-012-01")["code"] == ["c.go"]


@pytest.mark.parametrize(
    ("subject", "frm", "cards", "err"),
    [
        ("FEAT-012", "pm", [{"id": "T-013-01"}], "not a task of FEAT-012"),
        ("FEAT-012", "pm", [{"id": "T-012-01"}, {"id": "T-012-01"}], "duplicate ids"),
        ("FEAT-012", "pm", [{"id": "T-012-01", "after": ["T-012-07"]}], "after unknown task"),
        ("FEAT-012", "pm", [{"id": "T-012-01", "after": ["T-012-01"]}], "waits for itself"),
        ("T-012-01", "pm", [{"id": "T-012-02"}], "only on a feature"),
    ],
)
def test_null_context_rejects_bad_task_cards(
    nctx: tuple[NullContext, ProjectRef], tmp_path: Path, subject: str, frm: str, cards: Any, err: str
) -> None:
    ctx, proj = nctx
    errs = ctx.validate(proj, tmp_path, _plan(subject, frm, tasks=cards))
    assert any(err in e for e in errs), errs


def test_task_cards_only_from_pm_or_tech() -> None:
    h, _ = parse_handoff(ho("FEAT-012", "ba", "gate_spec", "needs_review", tasks=[{"id": "T-012-01"}]))
    assert h is not None and "tasks only from pm or tech" in validate_native(h)
