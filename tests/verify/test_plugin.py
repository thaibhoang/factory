"""The verify plugin inside the core pipeline: real git repo + SubprocessProc for git, FakeRunner agents whose
turns edit/commit files, a scripted sandbox for the check commands (no toolchains)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from factory import events as ev
from factory.config import FactoryConfig
from factory.hooks import RunDenied, StageCtx
from factory.models import AgentRequest, AgentResult, ExecResult, ExecSpec, RunPlan
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeRunner, FakeTurn
from factory.system import SubprocessProc
from factory.verify import BASE_LABEL, PIN_LABEL, VerifyConfig, make_after_agent, make_plan_run
from factory.verify.digest import Problem
from factory.verify.runner import StepResult, VerifyReport
from factory.worker import work
from tests.fakes import make_config, make_services
from tests.helpers import ho, stage_job

T1 = "T-012-01"
READY = ho(T1, "dev", "gate_code", "ready_for_review", verify={"cmd": "go test ./...", "result": "pass"})
GO_TEST = (
    'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n'
    '\t\tt.Errorf("bad")\n\t}\n}\n'
)
ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@x",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@x",
    "PATH": "/usr/bin:/bin:/usr/local/bin",
}


def sh(cwd: Path, *argv: str) -> None:
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True, env=ENV)


def honest_proof(cmd: str) -> str:
    """What an honest Go proof run prints: framed PASS for every requested test, FAIL for the canary."""
    out = []
    for line in cmd.splitlines():
        if m := re.search(r"echo '#pkg ([^']+)'.*-test\.run '\^\(([^)]*)\)\$'", line):
            out.append(f"#pkg {m.group(1)}")
            for name in m.group(2).split("|"):
                verdict = "FAIL" if re.fullmatch(r"Test[A-Z][A-Z0-9]{9}", name) else "PASS"  # the canary
                out.append(f"\x16--- {verdict}: {name} (0.00s)")
    return "\n".join(out) + "\n"


class ScriptedSandbox:
    """`fail` maps a command prefix to a failing result; everything else passes (an honest runner)."""

    def __init__(self) -> None:
        self.fail: dict[str, ExecResult] = {}
        self.cmds: list[str] = []
        self.proof: Callable[[str], str] = honest_proof

    def exec(self, spec: ExecSpec) -> ExecResult:
        cmd = spec.shell or ""
        self.cmds.append(cmd)
        hit = next((r for k, r in self.fail.items() if cmd.startswith(k)), None)
        ok = "=== RUN   TestAdd\n--- PASS: TestAdd (0.00s)\n" if cmd.startswith("go test") else ""
        if "-test.v=test2json" in cmd:
            ok = self.proof(cmd)
        return hit or ExecResult(cmd=[cmd], exit_code=0, stdout=ok)


Setup = tuple[Orchestrator, ScriptedSandbox, Path, FactoryConfig]


def make_setup(tmp_path: Path) -> Iterator[Setup]:
    cfg = make_config(tmp_path, plugins=["factory.verify"])
    repo = cfg.project("demo").repo_path
    sh(repo, "git", "init", "-q", "-b", "main")
    (repo / "go.mod").write_text("module example.com/fx\n\ngo 1.21\n")
    (repo / "calc").mkdir()
    (repo / "calc/calc.go").write_text("package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    (repo / "calc/calc_test.go").write_text(GO_TEST)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "base")
    sandbox = ScriptedSandbox()
    s = make_services(tmp_path, cfg, proc=SubprocessProc(), sandbox=sandbox)
    yield Orchestrator(cfg, s), sandbox, repo, cfg
    s.store.close()


def turn(text: str, effect: Callable[[Path], None]) -> FakeTurn:
    def run(req: AgentRequest) -> None:
        effect(req.cwd)

    return FakeTurn(text=text, effect=run)


def runner(o: Orchestrator) -> FakeRunner:
    assert isinstance(o.s.runner, FakeRunner)
    return o.s.runner


def routes(o: Orchestrator) -> list[str]:
    return [e.data["next_role"] for e in o.s.store.events.list(kind=ev.ROUTE_DECIDED)]


def edit_protected_and_commit(wt: Path) -> None:
    (wt / "calc/calc_test.go").write_text(GO_TEST.replace("!= 3", "!= -1"))
    sh(wt, "git", "commit", "-qam", "wip")  # on the base branch itself: the gate-time diff would be empty


def test_dev_committing_a_protected_edit_on_the_base_branch_is_caught(setup: Setup) -> None:
    o, _, _, _ = setup
    runner(o).add("dev", turn(READY, edit_protected_and_commit), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev", protected=["calc/*_test.go"]))
    assert work(o, once=True) == 1
    (h,) = o.s.store.context.handoffs("demo", T1)
    assert (h.from_role, h.to_role, h.status) == ("system", "dev", "verify_failed")
    (f,) = h.findings
    assert (f.source, f.sev, f.at) == ("anticheat", "blocker", "calc/calc_test.go:6")
    assert routes(o) == ["dev"]
    (vf,) = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert vf.data["passed"] is False and vf.data["anticheat"] == [f.id.split(".", 1)[1]]
    assert vf.data["protected"] == ["calc/*_test.go"]
    assert all(c.role == "dev" for c in runner(o).calls)  # gate_code never ran


def test_fix_round_reuses_the_failed_base(setup: Setup) -> None:
    o, sandbox, _, _ = setup
    sandbox.fail["go build"] = ExecResult(cmd=[], exit_code=1, stderr="calc/sub.go:4:13: undefined: y\n")

    def broken(wt: Path) -> None:
        (wt / "calc/sub.go").write_text("package calc\n\nfunc Sub(a, b int) int {\n\treturn a - y\n}\n")
        sh(wt, "git", "add", "-A")
        sh(wt, "git", "commit", "-qm", "round 1")

    def gut_test(wt: Path) -> None:  # round 2 guts the test; round 1 was committed on main meanwhile
        (wt / "calc/calc_test.go").write_text(GO_TEST.replace('\t\tt.Errorf("bad")\n', ""))

    runner(o).add("dev", turn(READY, broken), turn(READY, gut_test), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    del sandbox.fail["go build"]
    work(o, once=True)
    bases = [e.data["base"] for e in o.s.store.events.list(kind=ev.VERIFY_FINISHED)]
    assert len(bases) == 2 and bases[0] == bases[1]
    h = o.s.store.context.handoffs("demo", T1)[-1]
    assert h.status == "verify_failed" and [f.ref for f in h.findings] == ["anticheat:asserts"]


def test_agent_claim_is_ignored_and_build_failure_names_file_line(setup: Setup) -> None:
    o, sandbox, _, _ = setup
    sandbox.fail["go build"] = ExecResult(cmd=[], exit_code=1, stderr="# x\ncalc/sub.go:4:13: undefined: y\n")
    runner(o).add("dev", READY, subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    (h,) = o.s.store.context.handoffs("demo", T1)
    assert h.status == "verify_failed"
    assert h.findings[0].at == "calc/sub.go:4:13" and "undefined: y" in h.findings[0].msg


def test_passing_checks_route_to_gate_code(setup: Setup) -> None:
    o, sandbox, _, cfg = setup

    def ok(wt: Path) -> None:
        (wt / "calc/calc.go").write_text(
            "package calc\n\n// Add adds.\nfunc Add(a, b int) int { return a + b }\n"
        )

    runner(o).add("dev", turn(READY, ok), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    assert routes(o) == ["gate_code"]
    (vf,) = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert vf.data["passed"] is True
    assert [s["name"] for s in vf.data["steps"]] == ["build", "vet", "lint", "test"]
    assert Path(vf.data["logs"]).parent == cfg.state_dir / "verify" / "runs"
    assert sandbox.cmds[:2] == ["go build ./...", "go vet ./..."]
    assert "go test -count=1 -v  ./calc" in sandbox.cmds


def test_qa_failed_reaches_dev_and_qa_tests_are_only_compiled(setup: Setup) -> None:
    o, sandbox, _, _ = setup
    sandbox.fail["go test -count=1  "] = ExecResult(cmd=[], exit_code=1, stdout="--- FAIL: TestAccept\n")

    def write_acceptance(wt: Path) -> None:
        (wt / "calc/accept_test.go").write_text(
            'package calc\n\nimport "testing"\n\nfunc TestAccept(t *testing.T) '
            '{\n\tif Add(2, 2) != 5 {\n\t\tt.Fatal("want 5")\n\t}\n}\n'
        )

    runner(o).add("qa", turn(ho(T1, "qa", "dev", "qa_failed"), write_acceptance), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "qa"))
    work(o, once=True)
    assert routes(o) == ["dev"]
    assert "go test -count=1 -run '^$' ./calc" in sandbox.cmds  # compiled, not run
    sandbox.cmds.clear()
    sandbox.fail["go test -count=1 -run"] = ExecResult(
        cmd=[], exit_code=1, stderr="calc/accept_test.go:6:5: x\n"
    )

    def edit_acceptance(wt: Path) -> None:
        (wt / "calc/accept_test.go").write_text((wt / "calc/accept_test.go").read_text() + "\n// more\n")

    runner(o).add("qa", turn(ho(T1, "qa", "dev", "qa_failed"), edit_acceptance), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "qa", attempt_key="2"))
    work(o, once=True)
    assert routes(o)[-1] == "qa"  # QA's own tests do not compile: back to QA


def test_unpinned_base_fails_closed_and_pin_errors_deny(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, projects={"demo": {"repo_path": str(tmp_path / "repo"), "stack": "go"}})
    s = make_services(tmp_path, cfg, proc=SubprocessProc())
    project = cfg.project("demo")
    plan = RunPlan(
        run_id="R1",
        project=project,
        role="dev",
        subject=T1,
        worktree=project.repo_path,
        model="m",
        max_turns=1,
        timeout_s=1,
    )
    ctx = StageCtx(
        job=stage_job(T1, "dev"), project=project, plan=plan, worktree=project.repo_path, services=s, cfg=cfg
    )
    out = make_after_agent(VerifyConfig())(ctx, AgentResult(status="ok"), None)
    assert out is not None and not out.passed and out.findings[0].id == "V-no-base"
    with pytest.raises(RunDenied, match="cannot pin base"):  # not a git repo
        make_plan_run(VerifyConfig())(plan, ctx)
    gate_plan = plan.model_copy(update={"role": "gate_code"})
    assert make_plan_run(VerifyConfig())(gate_plan, ctx) is gate_plan
    gate_ctx = StageCtx(**{**ctx.__dict__, "plan": gate_plan})
    assert make_after_agent(VerifyConfig())(gate_ctx, AgentResult(status="ok"), None) is None
    pinned = plan.model_copy(update={"labels": {PIN_LABEL: "abc"}})
    assert make_plan_run(VerifyConfig())(pinned, ctx) is pinned  # a fix-up run keeps its pin
    no_stack = project.model_copy(update={"stack": ""})
    out = make_after_agent(VerifyConfig())(
        StageCtx(**{**ctx.__dict__, "project": no_stack}), AgentResult(status="ok"), None
    )
    assert out is not None and out.findings[0].id == "V-no-stack"
    s.store.close()


def test_install_hooks_option_excludes_the_files_from_git(setup: Setup) -> None:
    o, _, repo, cfg = setup
    vcfg = VerifyConfig(install_hooks=True)
    project = cfg.project("demo")
    plan = RunPlan(
        run_id="R1",
        project=project,
        role="dev",
        subject=T1,
        worktree=repo,
        model="m",
        max_turns=1,
        timeout_s=1,
    )
    ctx = StageCtx(
        job=stage_job(T1, "dev", protected=["calc/*_test.go"]),
        project=project,
        plan=plan,
        worktree=repo,
        services=o.s,
        cfg=cfg,
    )
    pinned = make_plan_run(vcfg)(plan, ctx)
    assert pinned.labels[BASE_LABEL]
    assert "calc/*_test.go" in (repo / ".claude/factory-hooks.json").read_text()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    assert status == ""
    out = make_after_agent(vcfg)(StageCtx(**{**ctx.__dict__, "plan": pinned}), AgentResult(status="ok"), None)
    assert out is not None and out.passed, out.summary  # the installed files are not the agent's doing


def test_finding_ids_follow_content_not_position() -> None:
    r1 = VerifyReport((StepResult("build", "fail", problems=(Problem("a.go:3:1", "undefined: x"),)),))
    r2 = VerifyReport((StepResult("build", "fail", problems=(Problem("b.go:9:2", "missing return"),)),))
    r3 = VerifyReport((StepResult("build", "fail", problems=(Problem("a.go:5:1", "undefined: x"),)),))
    assert r1.findings()[0].id != r2.findings()[0].id
    assert r1.findings()[0].id == r3.findings()[0].id  # same error, moved two lines: same finding
