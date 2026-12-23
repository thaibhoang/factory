"""verify block: deterministic gate (build/lint/tests through the Sandbox) + anti-cheat, as an `after_agent`
hook for author roles (default dev, qa). The agent's own `verify:` claim in its handoff is never read.

Nothing the agent can write is trusted after it ran. A `plan_run` hook pins the subject **before** the agent
runs: a manifest of the worktree (content hashes + stored copies, in the factory state dir) and the
merge-base of the task base ref and HEAD. The first pin per subject wins; a passing run moves it to the
tree it checked; a failed run never moves it. after_agent compares the worktree with that manifest only
(no git).
Dependencies are rebuilt from lockfiles into factory-owned dirs (profile `deps`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from factory import events as ev
from factory.config import FactoryConfig
from factory.hooks import AfterAgentHook, HookRegistry, PlanRunHook, RunDenied, StageCtx
from factory.ids import new_id
from factory.models import AgentResult, Event, Finding, GateOutcome, Handoff, RunPlan
from factory.plugins import Plugin
from factory.services import Services
from factory.system import LocalSandbox
from factory.verify import changeset
from factory.verify.changeset import ChangeSetError, Manifest
from factory.verify.cli import cli
from factory.verify.gate import VerifyConfig, dangerous, protected_in, verify_worktree
from factory.verify.install import HOOK_CONFIG, SETTINGS, install_hooks
from factory.verify.pins import Pin, VerifyState
from factory.verify.profile import load_profile

log = logging.getLogger(__name__)
BASE_LABEL = "verify_base"
PIN_LABEL = "verify_pin"


def _fail(fid: str, msg: str) -> GateOutcome:
    return GateOutcome(passed=False, summary=msg, findings=[Finding(id=fid, sev="blocker", msg=msg)])


def _base_ref(plan: RunPlan, ctx: StageCtx) -> str:
    return str(ctx.job.payload.get("base") or plan.env.get("CTX_BASE") or ctx.project.base_branch)


def _escalated_since(ctx: StageCtx, subject: str, since: str) -> bool:
    """A human took the subject over after the pin (resume gets a fresh pin of what the human left)."""
    t = datetime.fromisoformat(since)
    events = ctx.services.store.events.list(kind=ev.ESCALATED, project=ctx.project.name, subject=subject)
    return any(e.ts > t for e in events)


def make_plan_run(vcfg: VerifyConfig) -> PlanRunHook:
    def verify_pin(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        if plan.role not in vcfg.roles or PIN_LABEL in plan.labels:  # fix-up runs keep their pin
            return plan
        if not ctx.project.stack:
            return plan  # after_agent reports the missing stack
        st, proc, wt = VerifyState(ctx.cfg.state_dir), ctx.services.proc, plan.worktree
        profile = load_profile(ctx.project.stack)
        pin = st.pin(ctx.project.name, plan.subject)
        if pin is None or pin.worktree != str(wt) or _escalated_since(ctx, plan.subject, pin.created):
            sha = changeset.merge_base(proc, wt, _base_ref(plan, ctx))
            if not sha:
                raise RunDenied(
                    f"verify: cannot pin base {_base_ref(plan, ctx)!r} in {wt} (merge-base failed)"
                )
            manifest = changeset.pin_worktree(proc, wt, sha, st.store, dangerous(profile))
            pin = Pin(manifest.save(st.store), sha, str(wt), ctx.services.clock.now().isoformat())
            st.set_pin(ctx.project.name, plan.subject, pin)
        if vcfg.install_hooks:
            _install(ctx, wt, Manifest.load(st.store, pin.manifest), st)
        return plan.model_copy(
            update={"labels": {**plan.labels, PIN_LABEL: pin.manifest, BASE_LABEL: pin.base_sha}}
        )

    return verify_pin


def _install(ctx: StageCtx, wt: Path, manifest: Manifest, st: VerifyState) -> None:
    globs = [*(str(p) for p in ctx.job.payload.get("protected") or []), *protected_in(manifest, st.store)]
    install_hooks(wt, load_profile(ctx.project.stack), globs)
    code, out = changeset.git(ctx.services.proc, wt, "rev-parse", "--git-path", "info/exclude")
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
        st = VerifyState(ctx.cfg.state_dir)
        pin = st.pin(ctx.project.name, plan.subject)
        if not plan.labels.get(PIN_LABEL) or pin is None or pin.manifest != plan.labels[PIN_LABEL]:
            return _fail(
                "V-no-base", "verify pin missing or changed since the run started (plan_run hook missing?)"
            )
        s, payload = ctx.services, ctx.job.payload
        allow = payload.get("allow_config", False)
        try:
            g = verify_worktree(
                sandbox=s.sandbox,
                worktree=ctx.worktree,
                base=Manifest.load(st.store, pin.manifest),
                store=st.store,
                profile=load_profile(ctx.project.stack),
                vcfg=vcfg,
                log_dir=st.root / "runs" / plan.run_id,
                protected=[str(p) for p in payload.get("protected") or []],
                allow_config=allow if isinstance(allow, bool) else [str(a) for a in allow],
                collect_only=plan.role in vcfg.collect_only_roles,
                protect=plan.role in vcfg.protect_roles,
                deps_root=st.deps,
                cache_root=st.cache / ctx.project.stack,
            )
        except ChangeSetError as e:  # tampered state or an unreadable tree: fail closed
            return _fail("V-tamper", f"verify could not trust its baseline: {e}"[:300])
        if g.outcome.passed:  # the checked tree is the next baseline
            st.set_pin(
                ctx.project.name,
                plan.subject,
                Pin(g.head.save(st.store), pin.base_sha, pin.worktree, s.clock.now().isoformat()),
            )
        isolated = not isinstance(s.sandbox, LocalSandbox)
        if not isolated:
            log.warning("verify runs on the local sandbox: checks are not isolated from the agent's machine")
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
                    "base": pin.base_sha,
                    "pin": pin.manifest,
                    "steps": g.report.stats(),
                    "anticheat": [f.id for f in g.anticheat],
                    "protected": g.protected,
                    "isolated": isolated,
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

__all__ = ["BASE_LABEL", "PIN_LABEL", "PLUGIN", "VerifyConfig", "make_after_agent", "make_plan_run"]
