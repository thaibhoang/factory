"""verify block: deterministic gate (build/lint/tests through the Sandbox) + anti-cheat, as an `after_agent`
hook for author roles (default dev, qa). The agent's own `verify:` claim in its handoff is never read.

The base is pinned by a `plan_run` hook **before** the agent runs (`plan.labels["verify_base"]` = merge-base
of the task base ref and HEAD), so commits made by the agent (even on the base branch) stay in the change set.
After a failed check the next run of the same role on the subject reuses the pinned base while it is still an
ancestor of HEAD, so round-1 changes cannot be hidden by committing them before round 2.
"""

from __future__ import annotations

import logging
from pathlib import Path

from factory import events as ev
from factory.config import FactoryConfig
from factory.hooks import AfterAgentHook, HookRegistry, PlanRunHook, RunDenied, StageCtx
from factory.ids import new_id
from factory.models import AgentResult, Event, Finding, GateOutcome, Handoff, RunPlan
from factory.plugins import Plugin
from factory.services import Services
from factory.verify import changeset
from factory.verify.cli import cli
from factory.verify.gate import VerifyConfig, protected_at, verify_worktree
from factory.verify.install import HOOK_CONFIG, SETTINGS, install_hooks
from factory.verify.profile import load_profile

log = logging.getLogger(__name__)
BASE_LABEL = "verify_base"


def _fail(fid: str, msg: str) -> GateOutcome:
    return GateOutcome(passed=False, summary=msg, findings=[Finding(id=fid, sev="blocker", msg=msg)])


def _base_ref(plan: RunPlan, ctx: StageCtx) -> str:
    return str(ctx.job.payload.get("base") or plan.env.get("CTX_BASE") or ctx.project.base_branch)


def _previous_base(ctx: StageCtx, plan: RunPlan) -> str | None:
    """Pinned base of this role's last verify on the subject, if that run failed (the fix round reuses it)."""
    events = ctx.services.store.events.list(
        kind=ev.VERIFY_FINISHED, project=ctx.project.name, subject=plan.subject
    )
    mine = [e for e in events if e.role == plan.role]
    if mine and not mine[-1].data.get("passed") and mine[-1].data.get("base"):
        return str(mine[-1].data["base"])
    return None


def make_plan_run(vcfg: VerifyConfig) -> PlanRunHook:
    def verify_pin_base(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        if plan.role not in vcfg.roles or BASE_LABEL in plan.labels:  # fix-up runs keep the first pin
            return plan
        proc, wt = ctx.services.proc, plan.worktree
        prev = _previous_base(ctx, plan)
        sha = prev if prev and changeset.is_ancestor(proc, wt, prev) else changeset.merge_base(
            proc, wt, _base_ref(plan, ctx)
        )
        if not sha:
            raise RunDenied(f"verify: cannot pin base {_base_ref(plan, ctx)!r} in {wt} (merge-base failed)")
        if vcfg.install_hooks and ctx.project.stack:
            _install(proc, wt, ctx, sha)
        return plan.model_copy(update={"labels": {**plan.labels, BASE_LABEL: sha}})

    return verify_pin_base


def _install(proc: changeset.Proc, wt: Path, ctx: StageCtx, sha: str) -> None:
    globs = [*(str(p) for p in ctx.job.payload.get("protected") or []), *protected_at(proc, wt, sha)]
    install_hooks(wt, load_profile(ctx.project.stack), globs)
    code, out = changeset.git(proc, wt, "rev-parse", "--git-path", "info/exclude")
    if code == 0 and out.strip():  # keep the installed files out of `git add -A`
        exclude = (wt / out.strip()).resolve()
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        missing = [f"/{p}" for p in (SETTINGS, HOOK_CONFIG) if f"/{p}" not in text.splitlines()]
        if missing:
            sep = "" if text.endswith("\n") or not text else "\n"
            exclude.write_text(text + sep + "\n".join(missing) + "\n", encoding="utf-8")


def make_after_agent(vcfg: VerifyConfig) -> AfterAgentHook:
    def verify_after_agent(ctx: StageCtx, result: AgentResult, handoff: Handoff | None) -> GateOutcome | None:
        plan = ctx.plan
        if plan.role not in vcfg.roles:
            return None
        if not ctx.project.stack:
            return _fail("V-no-stack", f"project {ctx.project.name} has no `stack` (a verify profile name)")
        base_sha = plan.labels.get(BASE_LABEL)
        if not base_sha:  # fail closed: without a pinned base the change set cannot be trusted
            return _fail("V-no-base", "verify base was not pinned before the run (plan_run hook missing?)")
        s, payload = ctx.services, ctx.job.payload
        allow = payload.get("allow_config", False)
        g = verify_worktree(
            sandbox=s.sandbox,
            proc=s.proc,
            worktree=ctx.worktree,
            base_sha=base_sha,
            profile=load_profile(ctx.project.stack),
            vcfg=vcfg,
            log_dir=ctx.cfg.state_dir / "verify" / plan.run_id,
            protected=[str(p) for p in payload.get("protected") or []],
            allow_config=allow if isinstance(allow, bool) else [str(a) for a in allow],
            collect_only=plan.role in vcfg.collect_only_roles,
        )
        now = s.clock.now()
        s.events.emit(
            Event(
                id=new_id("E", now),
                ts=now,
                kind=ev.VERIFY_FINISHED,
                project=ctx.project.name,
                subject=plan.subject,
                role=plan.role,
                run_id=plan.run_id,
                job_id=ctx.job.id,
                data={
                    "passed": g.outcome.passed,
                    "base": base_sha,
                    "steps": g.report.stats(),
                    "anticheat": [f.id for f in g.anticheat],
                    "protected": g.protected,
                    "digest_tokens": len(g.digest) // 4,
                    "logs": str(g.report.log_dir),
                },
            )
        )
        return g.outcome

    return verify_after_agent


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    section = cfg.section("verify")
    vcfg = section if isinstance(section, VerifyConfig) else VerifyConfig()
    reg.add_plan_run(make_plan_run(vcfg))
    reg.add_after_agent(make_after_agent(vcfg))


PLUGIN = Plugin(name="verify", register=register, config_model=VerifyConfig, cli=cli)

__all__ = ["BASE_LABEL", "PLUGIN", "VerifyConfig", "make_after_agent", "make_plan_run"]
