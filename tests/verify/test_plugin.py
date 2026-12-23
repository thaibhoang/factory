"""The verify plugin inside the core pipeline (FakeRunner, FakeGit, FakeProc behind LocalSandbox)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from factory import events as ev
from factory.config import FactoryConfig
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeRunner
from factory.worker import work
from tests.fakes import FakeGit, FakeProc, make_config, make_services
from tests.helpers import ho, stage_job

T1 = "T-012-01"
READY = ho(T1, "dev", "gate_code", "ready_for_review", verify={"cmd": "go test ./...", "result": "pass"})
PROTECTED_EDIT = """diff --git a/calc/calc_test.go b/calc/calc_test.go
index 1..2 100644
--- a/calc/calc_test.go
+++ b/calc/calc_test.go
@@ -5,3 +5,3 @@ func TestAdd(t *testing.T) {
-\tif Add(1, 2) != 3 {
+\tif Add(1, 2) != -1 {
"""


Setup = tuple[Orchestrator, FakeGit, FakeProc, FactoryConfig]


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    cfg = make_config(tmp_path, plugins=["factory.verify"], verify={"roles": ["dev"]})
    git, proc = FakeGit(), FakeProc()
    s = make_services(tmp_path, cfg, git=git, proc=proc)
    yield Orchestrator(cfg, s), git, proc, cfg
    s.store.close()


def runner(o: Orchestrator) -> FakeRunner:
    assert isinstance(o.s.runner, FakeRunner)
    return o.s.runner


def test_dev_editing_a_protected_test_gets_verify_failed_and_no_gate(setup: Setup) -> None:
    o, git, _, cfg = setup
    git.diffs[str(cfg.project("demo").repo_path)] = PROTECTED_EDIT
    runner(o).add("dev", READY, READY, subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev", protected=["calc/*_test.go"]))
    assert work(o, once=True) == 1
    (h,) = o.s.store.context.handoffs("demo", T1)
    assert (h.from_role, h.to_role, h.status) == ("system", "dev", "verify_failed")
    (f,) = h.findings
    assert (f.source, f.sev, f.at) == ("anticheat", "blocker", "calc/calc_test.go:5")
    assert [e.data["next_role"] for e in o.s.store.events.list(kind=ev.ROUTE_DECIDED)] == ["dev"]
    (vf,) = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert vf.data["passed"] is False and vf.data["anticheat"] == [f.id.split(".", 1)[1]]
    assert all(c.role == "dev" for c in runner(o).calls)  # gate_code never ran


def test_agent_claim_is_ignored_and_build_failure_names_file_line(setup: Setup) -> None:
    o, _, proc, _ = setup
    proc.on(["bash", "-c", "go build ./..."], exit_code=1, stderr="# x\ncalc/sub.go:4:13: undefined: y\n")
    runner(o).add("dev", READY, subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    (h,) = o.s.store.context.handoffs("demo", T1)
    assert h.status == "verify_failed"
    assert h.findings[0].at == "calc/sub.go:4:13" and "undefined: y" in h.findings[0].msg


def test_passing_checks_route_to_gate_code(setup: Setup) -> None:
    o, _, proc, cfg = setup
    runner(o).add("dev", READY, subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    assert [e.data["next_role"] for e in o.s.store.events.list(kind=ev.ROUTE_DECIDED)] == ["gate_code"]
    (vf,) = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert vf.data["passed"] is True
    assert [s["name"] for s in vf.data["steps"]] == ["build", "vet", "lint", "test"]
    assert Path(vf.data["logs"]).parent == cfg.state_dir / "verify"
    cmds = [c["argv"][2] for c in proc.calls if c["argv"][:2] == ["bash", "-c"]]
    assert cmds[:2] == ["go build ./...", "go vet ./..."]


def test_roles_filter_and_missing_stack(tmp_path: Path) -> None:
    from factory.hooks import StageCtx
    from factory.models import AgentResult, RunPlan
    from factory.verify import VerifyConfig, make_after_agent

    cfg = make_config(tmp_path, projects={"demo": {"repo_path": str(tmp_path / "repo"), "stack": ""}})
    s = make_services(tmp_path, cfg)
    project = cfg.project("demo")
    plan = RunPlan(run_id="R1", project=project, role="dev", subject=T1, worktree=project.repo_path,
                   model="m", max_turns=1, timeout_s=1)
    ctx = StageCtx(job=stage_job(T1, "dev"), project=project, plan=plan, worktree=project.repo_path,
                   services=s, cfg=cfg)
    hook = make_after_agent(VerifyConfig())
    out = hook(ctx, AgentResult(status="ok"), None)
    assert out is not None and not out.passed and out.findings[0].id == "V-no-stack"
    gate_ctx = StageCtx(**{**ctx.__dict__, "plan": plan.model_copy(update={"role": "gate_code"})})
    assert hook(gate_ctx, AgentResult(status="ok"), None) is None
    s.store.close()
