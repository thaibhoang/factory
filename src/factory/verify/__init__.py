"""verify block: deterministic gate (build/lint/tests through the Sandbox) + anti-cheat, as an `after_agent`
hook for author roles (default dev, qa). The agent's own `verify:` claim in its handoff is never read."""

from __future__ import annotations

from factory import events as ev
from factory.config import FactoryConfig
from factory.hooks import AfterAgentHook, HookRegistry, StageCtx
from factory.ids import new_id
from factory.models import AgentResult, Event, Finding, GateOutcome, Handoff
from factory.plugins import Plugin
from factory.services import Services
from factory.verify.cli import cli
from factory.verify.gate import VerifyConfig, verify_worktree
from factory.verify.profile import load_profile


def make_after_agent(vcfg: VerifyConfig) -> AfterAgentHook:
    def verify_after_agent(ctx: StageCtx, result: AgentResult, handoff: Handoff | None) -> GateOutcome | None:
        if ctx.plan.role not in vcfg.roles:
            return None
        if not ctx.project.stack:
            msg = f"project {ctx.project.name} has no `stack` (verify profile: go, python, rails, ts)"
            return GateOutcome(
                passed=False, summary=msg, findings=[Finding(id="V-no-stack", sev="blocker", msg=msg)]
            )
        s, payload = ctx.services, ctx.job.payload
        allow = payload.get("allow_config", False)
        g = verify_worktree(
            sandbox=s.sandbox,
            git=s.git,
            proc=s.proc,
            worktree=ctx.worktree,
            base=str(payload.get("base") or ctx.project.base_branch),
            profile=load_profile(ctx.project.stack),
            vcfg=vcfg,
            log_dir=ctx.cfg.state_dir / "verify" / ctx.plan.run_id,
            protected=[str(p) for p in payload.get("protected") or []],
            allow_config=allow if isinstance(allow, bool) else [str(a) for a in allow],
        )
        now = s.clock.now()
        s.events.emit(
            Event(
                id=new_id("E", now),
                ts=now,
                kind=ev.VERIFY_FINISHED,
                project=ctx.project.name,
                subject=ctx.plan.subject,
                role=ctx.plan.role,
                run_id=ctx.plan.run_id,
                job_id=ctx.job.id,
                data={
                    "passed": g.outcome.passed,
                    "steps": g.report.stats(),
                    "anticheat": [f.id for f in g.anticheat],
                    "digest_tokens": len(g.digest) // 4,
                    "logs": str(g.report.log_dir),
                },
            )
        )
        return g.outcome

    return verify_after_agent


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    vcfg = cfg.section("verify")
    reg.add_after_agent(make_after_agent(vcfg if isinstance(vcfg, VerifyConfig) else VerifyConfig()))


PLUGIN = Plugin(name="verify", register=register, config_model=VerifyConfig, cli=cli)

__all__ = ["PLUGIN", "VerifyConfig", "make_after_agent"]
