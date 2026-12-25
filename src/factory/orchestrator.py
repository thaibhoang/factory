"""Stage pipeline (ARCHITECTURE §6): one `stage` job → one agent run (+ at most one handoff fix-up run)."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from factory import events as ev
from factory.config import FactoryConfig
from factory.handoff import fixup_instruction, instructions, parse_handoff, synthetic_handoff
from factory.hooks import RunDenied, StageCtx
from factory.ids import new_id
from factory.models import (
    AUTHOR_ROLES,
    FEATURE_RE,
    HUMAN,
    TASK_RE,
    AgentRequest,
    AgentResult,
    Event,
    Finding,
    GateOutcome,
    Handoff,
    Job,
    Pack,
    ProjectRef,
    RunPlan,
    StageResult,
    feature_of,
)
from factory.ports import HandoffError, Outage, StreamAction, StreamCallback
from factory.progress import visits_without_progress
from factory.routing import NEEDS_HUMAN, SPEC_READY
from factory.services import Services
from factory.store.human import READY_CAUSE, SPEC_CAUSE

log = logging.getLogger(__name__)

FIXUP_MAX_TURNS = 5
NO_RETRY_STATUSES = frozenset({"killed", "timeout", "budget"})  # no handoff can come out of these
ESCALATION_CAUSES = frozenset(
    {
        "needs_human",
        "max_visits",
        "rounds",
        "denied",
        "overflow",
        "no_handoff",
        "after_agent",
        "submit",
        "merge",
    }
)
ANSWERS_MAX_CHARS = 6000  # newest human answers win when a subject collected more than this
REQUEST_ROLES = frozenset({"ba", "gate_spec"})  # who writes and who checks the spec sees the original request
CHECK_NOTES_MAX_CHARS = 1200  # ≈ 300 tokens of passing-check summaries handed to the next stage
DISPATCHABLE = frozenset({"todo", "blocked"})  # task states a gate_plan approval (re)sends to dev
# payload keys inherited by the next stage job (protected/allow_config: verify; labels: cost attribution)
JOIN_KEY = "join_tasks"  # payload of the pm join job: the feature's tasks (feature.done when it starts)
CARRY_PAYLOAD = ("worktree", "base", "protected", "allow_config", "labels")
PLAN_OVERRIDES = ("model", "effort", "max_turns", "timeout_s", "max_cost_usd")


def _retryable(result: AgentResult) -> bool:
    """A fix-up run helps only if the agent actually worked and replied (not auth/API/spawn errors)."""
    return result.status == "ok" or (result.status == "error" and result.subtype == "error_max_turns")


def _asks_for_help(h: Handoff) -> bool:
    return h.status in ("blocked", NEEDS_HUMAN) or bool(h.open)


def _finding_data(f: Finding) -> dict[str, Any]:
    return f.model_dump(include={"id", "sev", "ref", "at", "msg", "source"})


def normalize_labels(raw: object) -> dict[str, str]:
    """Labels as `{name: value}` strings. A list of tags (`[trivial]`) becomes `{trivial: "true"}`; a single
    string is one tag; anything else (numbers, None, nested junk) is dropped."""
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, str | int | float | bool)}
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, list | tuple):
        return {str(t): "true" for t in raw if isinstance(t, str | int) and str(t)}
    return {}


def _labels(payload: dict[str, Any]) -> dict[str, str]:
    return normalize_labels(payload.get("labels"))


def check_notes(outcomes: list[GateOutcome]) -> str:
    """Summaries of passing after_agent outcomes (e.g. `evidence: unproven`) for the next stage, ≤ 300 tok."""
    text = "\n".join(f"- {o.summary.strip()}" for o in outcomes if o.passed and o.summary.strip())
    return text if len(text) <= CHECK_NOTES_MAX_CHARS else text[: CHECK_NOTES_MAX_CHARS - 1] + "…"


@cache
def role_prompt(role: str) -> str:
    return resources.files("factory").joinpath("prompts", f"{role}.md").read_text(encoding="utf-8")


class Orchestrator:
    def __init__(self, cfg: FactoryConfig, services: Services) -> None:
        self.cfg = cfg
        self.s = services

    # -- events
    def emit(
        self,
        kind: str,
        *,
        project: str,
        subject: str | None = None,
        role: str | None = None,
        run_id: str | None = None,
        job_id: str | None = None,
        **data: Any,
    ) -> None:
        self.s.events.emit(
            Event(
                id=new_id("E", self.s.clock.now()),
                ts=self.s.clock.now(),
                kind=kind,
                project=project,
                subject=subject,
                role=role,
                run_id=run_id,
                job_id=job_id,
                data=data,
            )
        )

    def _emit(self, kind: str, plan: RunPlan, job: Job, **data: Any) -> None:
        self.emit(
            kind,
            project=plan.project.name,
            subject=plan.subject,
            role=plan.role,
            run_id=plan.run_id,
            job_id=job.id,
            **data,
        )

    # -- pipeline
    def _feature_done(self, project: ProjectRef, job: Job) -> None:
        """`feature.done` when the pm join job starts: a worker with a merge queue runs it only after every
        task is merged, so the event means "all tasks done and merged". Once per join job (re-leases)."""
        tasks = job.payload.get(JOIN_KEY)
        if not isinstance(tasks, list):
            return
        seen = self.s.store.events.list(kind=ev.FEATURE_DONE, project=project.name, subject=job.subject)
        if any(e.job_id == job.id for e in seen):
            return
        self.emit(ev.FEATURE_DONE, project=project.name, subject=job.subject, job_id=job.id, tasks=tasks)

    def run_stage(self, job: Job) -> StageResult:
        if job.kind != "stage" or not job.role:
            raise ValueError(f"run_stage needs a stage job with a role, got kind={job.kind} role={job.role}")
        project = self.cfg.project(job.project)
        settled = self._already_waiting(job) or self._already_finished(job)
        if settled is not None:
            return settled
        worktree = Path(job.payload.get("worktree") or project.repo_path)
        plan = self._plan(job, project, worktree)
        self._emit(ev.RUN_PLANNED, plan, job, model=plan.model, effort=plan.effort, max_turns=plan.max_turns)
        self._feature_done(project, job)
        cap = self.cfg.max_visits_without_progress
        visits = self._visits_without_progress(project.name, plan.subject, plan.role)
        if visits >= cap:  # loop cap: this role keeps coming back to the subject and nothing moves forward
            reason = f"max_visits_without_progress {cap} reached for {plan.role} on {plan.subject}"
            self._escalate(plan, job, "max_visits", reason, visits=visits)
            return self._human(plan, None, "escalated")
        ctx = StageCtx(job=job, project=project, plan=plan, worktree=worktree, services=self.s, cfg=self.cfg)
        gated = self._plan_run(plan, ctx, job)
        if isinstance(gated, StageResult):
            return gated
        # a plan_run hook may move the run (e.g. into a task worktree): plan.worktree is authoritative
        plan, worktree = gated, gated.worktree
        ctx = replace(ctx, plan=plan, worktree=worktree)

        ctxp = self.s.context
        pack = ctxp.pack(project, worktree, plan.role, plan.subject, job.payload)
        if pack.overflow:
            self._escalate(plan, job, "overflow", "pack overflow", pack_tokens=pack.tokens)
            return self._human(plan, None, "escalated")

        before = ctxp.latest_handoff(project, worktree, plan.subject)
        result = self._run_agent(plan, self._prompt(plan, pack, job), pack, job)
        handoff, stored, errors = self._collect(project, worktree, plan, result, before)
        self._raise_outage(result, handoff)
        if handoff is None and _retryable(result):
            self._emit(ev.HANDOFF_INVALID, plan, job, errors=errors[:10])
            fix = plan.model_copy(
                update={
                    "run_id": new_id("R", self.s.clock.now()),
                    "attempt": plan.attempt + 1,
                    "max_turns": min(plan.max_turns, FIXUP_MAX_TURNS),
                }
            )
            self._emit(ev.RUN_RETRY, fix, job, reason="invalid handoff", previous_run=plan.run_id)
            gated = self._plan_run(fix, replace(ctx, plan=fix), job)  # budget is re-checked for the 2nd run
            if isinstance(gated, StageResult):
                return gated
            plan = gated.model_copy(update={"worktree": worktree})
            ctx = replace(ctx, plan=plan)
            fix_prompt = "\n".join(
                [
                    role_prompt(plan.role),
                    pack.notes,
                    instructions(plan.role, plan.subject, ctxp.statuses(plan.role, plan.subject)),
                    fixup_instruction(errors, result.final_text),
                ]
            )
            result = self._run_agent(plan, fix_prompt, pack, job)
            handoff, stored, errors = self._collect(project, worktree, plan, result, before)
            self._raise_outage(result, handoff)
        if handoff is None:
            self._emit(ev.HANDOFF_INVALID, plan, job, errors=errors[:10], run_status=result.status)
            self._escalate(plan, job, "no_handoff", f"no valid handoff (run {result.status})")
            return self._human(plan, None, "escalated")

        verify_failed = False
        outcomes = self.s.hooks.run_after_agent(ctx, result, handoff)
        failed = [o for o in outcomes if not o.passed]
        if failed:
            self._emit(
                ev.AFTER_AGENT_FAILED,
                plan,
                job,
                summaries=[o.summary for o in failed],
                findings=[_finding_data(f) for o in failed for f in o.findings],
            )
            if plan.role not in AUTHOR_ROLES:  # fail closed: a gate run that broke a check is not trusted
                self._escalate(plan, job, "after_agent", "after_agent failed on a non-author run")
                return self._human(plan, None, "escalated")
            synthetic = synthetic_handoff(plan.subject, plan.role, failed)
            if _asks_for_help(handoff):
                # keep the author's blocked/needs_human/open handoff, but record the failing checks first so
                # the next pack shows them and their rounds keep counting
                if self._submit(project, worktree, plan, job, synthetic) is None:
                    return self._human(plan, None, "escalated")
            else:
                handoff, stored, verify_failed = synthetic, False, True
        elif outcomes and plan.role in AUTHOR_ROLES:  # checked and passed (no outcome = nothing was checked)
            ctxp.checks_passed(project, worktree, plan.subject, plan.role)  # also for agent-stored handoffs
        if ctxp.finishes(project, worktree, handoff):
            return self._finish(project, worktree, plan, job, handoff, stored)
        if not stored:
            submitted = self._submit(project, worktree, plan, job, handoff)
            if submitted is None:
                return self._human(plan, None, "escalated")
            handoff = submitted
        else:
            self._accepted(plan, job, handoff)
        assert handoff.id is not None
        self.s.store.runs.set_handoff(plan.run_id, handoff.id)

        next_role = ctxp.route(project, worktree, handoff)
        if next_role != HUMAN and self._needs_spec_approval(project.name, handoff):
            return self._ask_approval(plan, job, handoff)
        self._emit(ev.ROUTE_DECIDED, plan, job, handoff_id=handoff.id, next_role=next_role)
        if next_role == HUMAN:
            asked = handoff.status == NEEDS_HUMAN or (bool(handoff.open) and plan.role == "pm")
            cause = "needs_human" if asked else "rounds"  # otherwise the context escalated a repeated finding
            reason = f"routed to human after {handoff.status}"
            self._escalate(
                plan,
                job,
                cause,
                reason,
                handoff_id=handoff.id,
                status=handoff.status,
                to=handoff.to_role,
                questions=list(handoff.open),
            )
            return self._human(plan, handoff.id, "escalated")
        if (
            next_role == "dev"
            and FEATURE_RE.match(handoff.subject)
            and not ctxp.builds_whole_features()
            and not ctxp.tasks(project, worktree, handoff.subject)
        ):  # an agent-stored handoff is not checked by `validate`
            reason = f"{handoff.subject} was sent to dev without any task"
            self._escalate(plan, job, "needs_human", reason, handoff_id=handoff.id, questions=[reason])
            return self._human(plan, handoff.id, "escalated")
        enqueued = self._enqueue_next(job, plan, project, worktree, handoff, next_role, check_notes(outcomes))
        return StageResult(
            run_id=plan.run_id,
            handoff_id=handoff.id,
            next_role=next_role,
            status="verify_failed" if verify_failed else "routed",
            enqueued=enqueued,
        )

    # -- spec approval
    def _needs_spec_approval(self, project: str, h: Handoff) -> bool:
        """A finished spec always waits for the human. `pm` may not go on either while the feature has no
        approved spec (it can get there without one, e.g. to look at the BA's open questions)."""
        if not self.cfg.projects[project].approve_spec or not FEATURE_RE.match(h.subject):
            return False
        if (h.from_role, h.status) in SPEC_READY:
            return True
        return h.from_role == "pm" and not self.s.store.human.spec_approved(project, h.subject)

    def _ask_approval(self, plan: RunPlan, job: Job, h: Handoff) -> StageResult:
        """Stop here: nothing is enqueued, the human's `approve` (or `answer`) enqueues the next stage."""
        with self.s.store.db.tx():
            self._emit(ev.ROUTE_DECIDED, plan, job, handoff_id=h.id, next_role=HUMAN)
            self._emit(
                ev.APPROVAL_REQUESTED,
                plan,
                job,
                cause=SPEC_CAUSE,
                reason=f"the spec of {plan.subject} is ready for your approval",
                handoff_id=h.id,
                questions=list(h.open),
                worktree=str(plan.worktree),
            )
        return self._human(plan, h.id, "waiting")

    def _already_waiting(self, job: Job) -> StageResult | None:
        """A re-run (crash before the job completed) of the job that asked for an approval does nothing."""
        for e in self.s.store.events.list(
            kind=ev.APPROVAL_REQUESTED, project=job.project, subject=job.subject
        ):
            if e.job_id == job.id:
                return StageResult(
                    run_id=e.run_id, handoff_id=e.data["handoff_id"], next_role=HUMAN, status="waiting"
                )
        return None

    def _already_finished(self, job: Job) -> StageResult | None:
        """A re-run (crash before the job completed) of the job that finished a feature does nothing."""
        for e in self.s.store.events.list(kind=ev.FEATURE_READY, project=job.project, subject=job.subject):
            if e.job_id == job.id:
                return StageResult(
                    run_id=e.run_id, handoff_id=e.data["handoff_id"], next_role=HUMAN, status="done"
                )
        return None

    def _finish(
        self, project: ProjectRef, worktree: Path, plan: RunPlan, job: Job, h: Handoff, stored: bool
    ) -> StageResult:
        """Stop the pipeline on a finished feature. One transaction, so a crash leaves either nothing or the
        handoff, its events and the ready request."""
        with self.s.store.db.tx():
            if stored:
                self._accepted(plan, job, h)
            else:
                submitted = self._submit(project, worktree, plan, job, h)
                if submitted is None:
                    return self._human(plan, None, "escalated")
                h = submitted
            assert h.id is not None
            self.s.store.runs.set_handoff(plan.run_id, h.id)
            self._emit(ev.ROUTE_DECIDED, plan, job, handoff_id=h.id, next_role=HUMAN)
            branch = f"ctx/{plan.subject}"
            self._emit(
                ev.FEATURE_READY,
                plan,
                job,
                cause=READY_CAUSE,
                reason=f"{plan.subject} is ready for your review and merge (branch {branch})",
                handoff_id=h.id,
                branch=branch,
                worktree=str(plan.worktree),
            )
        return self._human(plan, h.id, "done")

    @staticmethod
    def _raise_outage(result: AgentResult, handoff: Handoff | None) -> None:
        if result.outage is not None and handoff is None:  # a handoff stored before the outage still counts
            raise Outage(result.outage)

    def _plan_run(self, plan: RunPlan, ctx: StageCtx, job: Job) -> RunPlan | StageResult:
        try:
            return self.s.hooks.run_plan_run(plan, ctx)
        except RunDenied as e:
            self._emit(ev.RUN_DENIED, plan, job, reason=e.reason)
            if not e.escalate:
                return StageResult(run_id=plan.run_id, handoff_id=None, next_role=None, status="denied")
            self._escalate(plan, job, "denied", f"run denied: {e.reason}")
            return self._human(plan, None, "denied")

    @staticmethod
    def _human(plan: RunPlan, handoff_id: str | None, status: Any) -> StageResult:
        return StageResult(run_id=plan.run_id, handoff_id=handoff_id, next_role=HUMAN, status=status)

    def _visits_without_progress(self, project: str, subject: str, role: str) -> int:
        kinds = [ev.ROUTE_DECIDED, ev.HANDOFF_ACCEPTED, ev.ESCALATED, ev.APPROVAL_REQUESTED]
        events = self.s.store.events.subject_tree(project, subject, kinds)
        return visits_without_progress(events, subject, role)

    def _escalate(self, plan: RunPlan, job: Job, cause: str, reason: str, **data: Any) -> None:
        """`escalated` event; `cause` ∈ ESCALATION_CAUSES for metrics, `reason` for humans."""
        assert cause in ESCALATION_CAUSES, cause
        data["worktree"] = str(plan.worktree)
        self._emit(ev.ESCALATED, plan, job, cause=cause, reason=reason, **data)

    def _submit(
        self, project: ProjectRef, worktree: Path, plan: RunPlan, job: Job, h: Handoff
    ) -> Handoff | None:
        """Submit + `handoff.accepted` (with the stored ids). None after HandoffError (events emitted)."""
        try:
            stored = self.s.context.submit_handoff(project, worktree, h)
        except HandoffError as e:
            self._emit(ev.HANDOFF_INVALID, plan, job, errors=e.errors[:10])
            self._escalate(plan, job, "submit", "handoff rejected at submit")
            return None
        self._accepted(plan, job, stored)
        return stored

    def _accepted(self, plan: RunPlan, job: Job, h: Handoff) -> None:
        self._emit(
            ev.HANDOFF_ACCEPTED,
            plan,
            job,
            handoff_id=h.id,
            status=h.status,
            to=h.to_role,
            findings=[_finding_data(f) for f in h.findings],
            closed=list(h.closed),
            resolves=list(h.resolves),
        )

    # -- steps
    def _plan(self, job: Job, project: ProjectRef, worktree: Path) -> RunPlan:
        assert job.role is not None
        rc = self.cfg.role(job.role)
        values: dict[str, Any] = {
            "model": rc.model,
            "effort": rc.effort,
            "max_turns": rc.max_turns,
            "timeout_s": rc.timeout_s,
            "max_cost_usd": rc.max_cost_usd,
        }
        values.update({k: job.payload[k] for k in PLAN_OVERRIDES if k in job.payload})
        return RunPlan(
            run_id=new_id("R", self.s.clock.now()),
            project=project,
            role=job.role,
            subject=job.subject,
            worktree=worktree,
            allowed_tools=tuple(rc.allowed_tools),
            attempt=max(job.attempts, 1),
            labels={**_labels(job.payload), "job_id": job.id},
            **values,
        )

    def _prompt(self, plan: RunPlan, pack: Pack, job: Job) -> str:
        parts = [role_prompt(plan.role)]
        if pack.push and pack.text:
            parts.append("# Context pack\n" + pack.text)
        if pack.notes:
            parts.append(pack.notes)
        if job.payload.get("instructions"):
            parts.append("## Instructions\n" + str(job.payload["instructions"]))
        elif plan.role in REQUEST_ROLES:
            request = self.s.store.human.feature_request(plan.project.name, plan.subject)
            if request:
                parts.append("## Original request\n" + request)
        answers = self._answers(plan)
        if answers:
            parts.append(answers)
        if job.payload.get("check_notes"):
            notes = str(job.payload["check_notes"])[:CHECK_NOTES_MAX_CHARS]
            parts.append("## Factory checks on the previous stage (passed, with notes)\n" + notes)
        parts.append(instructions(plan.role, plan.subject, self.s.context.statuses(plan.role, plan.subject)))
        return "\n".join(parts)

    def _answers(self, plan: RunPlan) -> str:
        """Human answers on the subject (a task also gets its feature's), for every stage that follows."""
        blocks: list[str] = []
        room = ANSWERS_MAX_CHARS
        for r in reversed(self.s.store.human.answers(plan.project.name, plan.subject)):
            asked = "; ".join(r.questions) or r.reason
            block = f"- {r.subject}, asked by {r.role or 'the factory'}: {asked[:500]}\n  Answer: {r.answer}"
            if blocks and len(block) > room:
                break
            blocks.append(block[:ANSWERS_MAX_CHARS])
            room -= len(block)
        if not blocks:
            return ""
        head = "## Decisions by the human (final: follow them, do not ask again; later ones win)\n"
        return head + "\n".join(reversed(blocks))

    def _run_agent(self, plan: RunPlan, prompt: str, pack: Pack, job: Job) -> AgentResult:
        transcript = self.cfg.state_dir / "transcripts" / f"{plan.run_id}.jsonl"
        req = AgentRequest(
            prompt=prompt,
            cwd=plan.worktree,
            model=plan.model,
            effort=plan.effort,
            max_turns=plan.max_turns,
            timeout_s=plan.timeout_s,
            max_cost_usd=plan.max_cost_usd,
            allowed_tools=tuple(dict.fromkeys((*plan.allowed_tools, *pack.allowed_tools))),
            env={**plan.env, **pack.env},
            transcript_path=transcript,
            role=plan.role,
            subject=plan.subject,
        )
        self.s.store.runs.start(
            plan, job_id=job.id, started_at=self.s.clock.now(), pack_hash=pack.hash, pack_tokens=pack.tokens
        )
        self._emit(ev.RUN_STARTED, plan, job, model=plan.model, pack_tokens=pack.tokens, attempt=plan.attempt)
        on_stream: StreamCallback | None = None
        if self.s.hooks.has_on_stream:

            def on_stream(e: dict[str, Any]) -> StreamAction:
                return self.s.hooks.run_on_stream(plan, e)

        try:
            result = self.s.runner.run(req, on_stream)
        except Exception as e:  # runner bug or spawn failure: record it, never lose the run row
            log.exception("runner failed for %s", plan.run_id)
            result = AgentResult(
                status="error",
                final_text=f"runner error: {type(e).__name__}: {e}",
                transcript_path=transcript,
            )
        self.s.store.runs.finish(plan.run_id, result, finished_at=self.s.clock.now())
        u = result.usage
        self._emit(
            ev.RUN_FINISHED,
            plan,
            job,
            status=result.status,
            exit_code=result.exit_code,
            cost_usd=u.cost_usd,
            input_tokens=u.input_tokens,
            output_tokens=u.output_tokens,
            cache_read_tokens=u.cache_read_tokens,
            cache_write_tokens=u.cache_write_tokens,
            num_turns=u.num_turns,
            model_used=result.model,
            usage_estimated=result.usage_estimated,
            subtype=result.subtype,
        )
        if result.status == "killed":
            self._emit(ev.RUN_KILLED, plan, job, reason=result.kill_reason)
        return result

    def _collect(
        self, project: ProjectRef, worktree: Path, plan: RunPlan, result: AgentResult, before: Handoff | None
    ) -> tuple[Handoff | None, bool, list[str]]:
        """(handoff, already_stored, errors). Prefers a handoff the agent stored via the context provider."""
        ctxp = self.s.context
        after = ctxp.latest_handoff(project, worktree, plan.subject)
        if (
            after is not None
            and after.from_role == plan.role
            and after.id
            and (before is None or after.id != before.id)
        ):
            return after, True, []
        if result.status in NO_RETRY_STATUSES:
            return None, False, [f"run ended with status {result.status}"]
        h, errs = parse_handoff(result.final_text)
        if h is None:
            return None, False, errs
        if h.subject != plan.subject:
            errs.append(f"subject must be {plan.subject}")
        if h.from_role != plan.role:
            errs.append(f"from must be {plan.role}")
        errs += ctxp.validate(project, worktree, h)
        return (None, False, errs) if errs else (h, False, [])

    def _task_acs(self, job: Job, project: ProjectRef, worktree: Path, task: str) -> int | None:
        """Count of `task`'s ACs: payload `acs` (only a hand-enqueued job has it: `acs` is not carried, a
        fan-out payload is shared by every task), else the task card's `acs`, else None."""
        acs = job.payload.get("acs")
        if acs is None:
            acs = self.s.context.task_meta(project, worktree, task).get("acs")
        return len(acs) if isinstance(acs, list) else None

    def _enqueue_next(
        self,
        job: Job,
        plan: RunPlan,
        project: ProjectRef,
        worktree: Path,
        h: Handoff,
        next_role: str,
        notes: str = "",
    ) -> list[str]:
        assert h.id is not None
        payload = {k: job.payload[k] for k in CARRY_PAYLOAD if k in job.payload}
        if "worktree" in payload or worktree != project.repo_path:
            payload["worktree"] = str(worktree)  # where this stage actually ran (plan_run may have moved it)
        payload["handoff_id"] = h.id
        if "labels" in payload:  # never let a malformed `labels` crash fan-out or reach cost routing
            payload["labels"] = normalize_labels(payload["labels"])
        if notes:  # passing-check summaries go to the next stage only (not carried further)
            payload["check_notes"] = notes
        subjects: list[tuple[str, str]] = []  # (subject, idempotency key)
        task_labels: dict[str, dict[str, Any]] = {}
        join_tasks: dict[str, list[str]] = {}
        # tasks go out on a plan approval, and when pm/tech send a feature with (new) task cards straight to
        # dev (e.g. a follow-up task found at the join)
        fan_out = (plan.role == "gate_plan" and h.status == "approved") or (
            plan.role in ("pm", "tech") and h.status == "ready_for_dev"
        )
        if fan_out and FEATURE_RE.match(h.subject):
            tasks = self.s.context.tasks(project, worktree, h.subject)
            if not tasks:  # a feature without tasks is built as one unit
                subjects = [(h.subject, f"{h.subject}:{next_role}:{h.id}")]
            else:  # (re-)dispatch tasks not started or blocked; tasks in flight are left alone
                ready = [t for t, st in tasks.items() if st in DISPATCHABLE]
                subjects = [(t, f"{t}:{next_role}:{h.id}") for t in ready]
                for t in ready:  # task card labels (e.g. trivial) join the inherited ones
                    card = normalize_labels(self.s.context.task_meta(project, worktree, t).get("labels"))
                    if card:
                        task_labels[t] = {**payload.get("labels", {}), **card}
        elif plan.role == "qa" and h.status == "done" and TASK_RE.match(h.subject):
            feat = feature_of(h.subject)
            assert feat is not None
            tasks = self.s.context.tasks(project, worktree, feat)
            pending = sorted(t for t, st in tasks.items() if st != "done")
            acs = self._task_acs(job, project, worktree, h.subject)
            self._emit(ev.TASK_DONE, plan, job, task=h.subject, pending=pending, acs=acs)
            if not pending:  # join: the feature goes back to pm once every task is done
                done = hashlib.sha1(",".join(sorted(tasks)).encode()).hexdigest()[:8]  # new wave → new key
                # feature ids repeat across projects and the key is unique in the whole queue
                subjects = [(feat, f"{project.name}:{feat}:{next_role}:tasks-done:{done}")]
                join_tasks[feat] = sorted(tasks)  # feature.done is emitted when this join job starts
        else:
            subjects = [(h.subject, f"{h.subject}:{next_role}:{h.id}")]
        out = []
        for subject, key in subjects:
            job_payload = dict(payload)
            if subject in task_labels:
                job_payload["labels"] = task_labels[subject]
            if subject in join_tasks:
                job_payload[JOIN_KEY] = join_tasks[subject]
            j = self.s.queue.enqueue(
                Job(
                    id=new_id("J", self.s.clock.now()),
                    kind="stage",
                    project=project.name,
                    subject=subject,
                    role=next_role,
                    payload=job_payload,
                    idempotency_key=key,
                )
            )
            self.emit(
                ev.JOB_ENQUEUED,
                project=project.name,
                subject=subject,
                role=next_role,
                job_id=j.id,
                key=key,
                parent_job=job.id,
            )
            out.append(j.id)
        return out
