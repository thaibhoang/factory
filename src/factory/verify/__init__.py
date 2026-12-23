"""verify block: deterministic gate (build/lint/tests through the Sandbox) + anti-cheat, as an `after_agent`
hook for author roles (default dev, qa). The agent's own `verify:` claim in its handoff is never read.

Nothing the agent can write is trusted after it ran. A `plan_run` hook pins the subject once, **before** its
first verified run: a manifest of the worktree (content hashes + stored copies in the factory state dir), the
merge-base of the task base ref and HEAD, and pristine copies of the protected files. The pin never moves:
every check covers the whole delta since the pin. Protected files are judged against their pristine copies;
only QA's passing runs (for the payload-protected acceptance tests QA writes) and a human
(`factory verify accept-protected`) change those. Dependencies are rebuilt from lockfiles into
factory-owned dirs; protected tests are proven in a scoring copy (`proof.py`).

Residual risk: code under test runs inside the test runner's process and the protected tests are visible
to the agent. The proof (pristine tests, canary, scoring copy without agent conftest/TestMain) and the static
tamper rules (profile `tamper`) stop the known forms, not every possible in-process tampering. gate_code
reviewing the diff is the backstop; a pass shows `evidence: proven|unproven` in the outcome summary.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory import events as ev
from factory.config import FactoryConfig
from factory.hooks import AfterAgentHook, HookRegistry, PlanRunHook, RunDenied, StageCtx
from factory.ids import new_id
from factory.models import AgentResult, Event, Finding, GateOutcome, Handoff, ProjectRef, RunPlan
from factory.plugins import Plugin
from factory.ports import Proc, Sandbox
from factory.services import Services
from factory.system import LocalSandbox, with_stack
from factory.verify import changeset
from factory.verify.changeset import ChangeSetError, Manifest
from factory.verify.cli import cli
from factory.verify.gate import VerifyConfig, dangerous, protected_in, verify_worktree
from factory.verify.globs import match_any
from factory.verify.install import HOOK_CONFIG, SETTINGS, install_hooks
from factory.verify.pins import Pin, VerifyState
from factory.verify.profile import load_profile

log = logging.getLogger(__name__)
BASE_LABEL = "verify_base"
PIN_LABEL = "verify_pin"
DEPS_REBUILT = "verify.deps_rebuilt"
PROTECTED_ACCEPTED = "verify.protected_accepted"


def _fail(fid: str, msg: str) -> GateOutcome:
    return GateOutcome(passed=False, summary=msg, findings=[Finding(id=fid, sev="blocker", msg=msg)])


def _base_ref(plan: RunPlan, ctx: StageCtx) -> str:
    return str(ctx.job.payload.get("base") or plan.env.get("CTX_BASE") or ctx.project.base_branch)


def _payload_globs(ctx: StageCtx) -> list[str]:
    return [str(p) for p in ctx.job.payload.get("protected") or []]


def make_plan_run(vcfg: VerifyConfig) -> PlanRunHook:
    def verify_pin(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        if plan.role not in vcfg.roles or PIN_LABEL in plan.labels:  # fix-up runs keep their pin
            return plan
        if not ctx.project.stack:
            return plan  # after_agent reports the missing stack
        st, proc, wt = VerifyState(ctx.cfg.state_dir), ctx.services.proc, plan.worktree
        pin = st.pin(ctx.project.name, plan.subject)
        if pin is None:  # once per subject, before any agent touched it
            sha = changeset.merge_base(proc, wt, _base_ref(plan, ctx))
            if not sha:
                raise RunDenied(
                    f"verify: cannot pin base {_base_ref(plan, ctx)!r} in {wt} (merge-base failed)"
                )
            manifest = changeset.pin_worktree(
                proc, wt, sha, st.store, dangerous(load_profile(ctx.project.stack))
            )
            pin = Pin(manifest.save(st.store), sha, str(wt), ctx.services.clock.now().isoformat())
        origin = Manifest.load(st.store, pin.manifest)
        globs = [*_payload_globs(ctx), *protected_in(origin, st.store)]
        # protected files that existed at the pin are pristine as pinned (never as an agent left them)
        add = {p: e.digest for p, e in origin.files.items() if match_any(p, globs) and p not in pin.protected}
        if add or st.pin(ctx.project.name, plan.subject) is None:
            pin = Pin(pin.manifest, pin.base_sha, pin.worktree, pin.created, {**pin.protected, **add})
            st.set_pin(ctx.project.name, plan.subject, pin)
        if vcfg.install_hooks:
            _install(ctx, wt, plan.role, origin, st, vcfg)
        return plan.model_copy(
            update={"labels": {**plan.labels, PIN_LABEL: pin.manifest, BASE_LABEL: pin.base_sha}}
        )

    return verify_pin


def _install(
    ctx: StageCtx, wt: Path, role: str, origin: Manifest, st: VerifyState, vcfg: VerifyConfig
) -> None:
    payload = _payload_globs(ctx) if role in vcfg.protect_roles else []
    globs = [*payload, *protected_in(origin, st.store)]
    install_hooks(wt, load_profile(ctx.project.stack), globs, deny_paths=[str(ctx.cfg.state_dir.resolve())])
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
                "V-no-base", "verify pin missing or changed since the run started (plan_run missing?)"
            )
        s, payload = ctx.services, ctx.job.payload
        allow = payload.get("allow_config", False)
        protects = plan.role in vcfg.protect_roles
        payload_globs = _payload_globs(ctx)
        try:
            origin = Manifest.load(st.store, pin.manifest)
            repo_globs = protected_in(origin, st.store)
            active = [*(payload_globs if protects else []), *repo_globs]
            # QA writes the payload-protected acceptance tests: they are judged by the repo globs only
            pristine = {p: d for p, d in pin.protected.items() if match_any(p, active)}
            done = handoff is not None and handoff.status == "done"
            g = verify_worktree(
                sandbox=with_stack(s.sandbox, ctx.project.stack),
                worktree=ctx.worktree,
                base=origin,
                store=st.store,
                profile=load_profile(ctx.project.stack),
                vcfg=vcfg,
                log_dir=st.root / "runs" / plan.run_id,
                protected=active,
                pristine=pristine,
                own=[] if protects else payload_globs,
                allow_config=allow if isinstance(allow, bool) else [str(a) for a in allow],
                collect_only=plan.role in vcfg.collect_only_roles and not done,  # qa `done` runs the tests
                deps_root=st.deps,
                cache_root=st.cache / ctx.project.stack,
            )
        except ChangeSetError as e:  # tampered state or an unreadable tree: fail closed
            return _fail("V-tamper", f"verify could not trust its baseline: {e}"[:300])
        if g.outcome.passed and not protects and payload_globs:
            # QA's passing run: its acceptance tests become the pristine copies dev is held to
            own = {
                p: e.digest
                for p, e in g.head.files.items()
                if match_any(p, payload_globs) and not match_any(p, repo_globs)
            }
            kept = {p: d for p, d in pin.protected.items() if not match_any(p, payload_globs) or p in own}
            st.set_pin(
                ctx.project.name,
                plan.subject,
                Pin(pin.manifest, pin.base_sha, pin.worktree, pin.created, {**kept, **own}),
            )
        isolated = not isinstance(s.sandbox, LocalSandbox)
        if not isolated:
            log.warning("verify runs on the local sandbox: checks are not isolated from the agent's machine")
        rebuilt = [x.note for x in g.report.steps if x.name == "deps" and x.note.startswith("rebuilt")]
        if rebuilt:
            _emit(ctx, DEPS_REBUILT, {"reason": rebuilt[0]})
        _emit(
            ctx,
            ev.VERIFY_FINISHED,
            {
                "passed": g.outcome.passed,
                "base": pin.base_sha,
                "pin": pin.manifest,
                "steps": g.report.stats(),
                "anticheat": [f.id for f in g.anticheat],
                "protected": g.protected,
                "proven": g.proven,
                "isolated": isolated,
                "digest_tokens": len(g.digest) // 4,
                "logs": str(g.report.log_dir),
            },
        )
        return g.outcome

    return verify_after_agent


def _emit(ctx: StageCtx, kind: str, data: dict[str, Any]) -> None:
    now = ctx.services.clock.now()
    ctx.services.events.emit(
        Event(
            id=new_id("E", now),
            ts=now,
            kind=kind,
            project=ctx.project.name,
            subject=ctx.plan.subject,
            role=ctx.plan.role,
            run_id=ctx.plan.run_id,
            job_id=ctx.job.id,
            data=data,
        )
    )


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    section = cfg.section("verify")
    vcfg = section if isinstance(section, VerifyConfig) else VerifyConfig()
    reg.add_plan_run(make_plan_run(vcfg))
    reg.add_after_agent(make_after_agent(vcfg))


def merge_verifier(
    cfg: FactoryConfig, sandbox: Sandbox, proc: Proc
) -> Callable[[ProjectRef, Path, str], tuple[bool, str]]:
    """The merge queue's verifier: anti-cheat + verify of a merged feature worktree against the feature head
    before the merge (`base`, a sha), with the repo's `.factory/protected.yaml` at that commit."""
    section = cfg.section("verify")
    vcfg = section if isinstance(section, VerifyConfig) else VerifyConfig()
    st = VerifyState(cfg.state_dir)

    def verify_merge(project: ProjectRef, worktree: Path, base: str) -> tuple[bool, str]:
        if not project.stack:
            return False, f"project {project.name} has no `stack` (a verify profile name)"
        profile = load_profile(project.stack)
        try:
            manifest = changeset.pin_commit(proc, worktree, base, st.store, dangerous(profile))
            g = verify_worktree(
                sandbox=with_stack(sandbox, project.stack),
                worktree=worktree,
                base=manifest,
                store=st.store,
                profile=profile,
                vcfg=vcfg,
                log_dir=st.root / "merges" / new_id("V"),
                deps_root=st.deps,
                cache_root=st.cache / project.stack,
            )
        except ChangeSetError as e:
            return False, f"verify could not trust its baseline: {e}"[:300]
        return g.outcome.passed, g.digest

    return verify_merge


PLUGIN = Plugin(name="verify", register=register, config_model=VerifyConfig, cli=cli)

__all__ = [
    "BASE_LABEL",
    "PIN_LABEL",
    "PLUGIN",
    "VerifyConfig",
    "make_after_agent",
    "make_plan_run",
    "merge_verifier",
]
