# FEAT-001 technical plan: give a feature a real end

Spec: `docs/specs/FEAT-001.md`. No migration, no new config, no ADR (everything here is easy to reverse).

## Decisions

1. **`ROUTES` stays as it is.** `pm`/`done` is a separate rule in `routing.py`, and the context provider says
   which statuses a run may use. So ctxkit and task runs never see it (AC4, AC12).
2. **The provider decides what a finish is** (`finishes(...)`). `route` returns `human` both for a finish and for
   a repeated finding, so the orchestrator cannot tell them apart from the route alone.
3. **A finish is one transaction**: handoff, `handoff.accepted`, `route.decided`, `feature.ready` and the
   request are committed together. This replaces the "recover from the stored handoff" idea in H-FEAT-001-03.
   A stored handoff has no job id, so recovery could mistake a job resumed by an answer for a crashed one and
   swallow the answer. With one transaction there is no half-finished state to recover: a crash before the
   commit leaves nothing, and the re-run starts clean.
4. **`feature.ready` marks the job as finished.** A re-run of that job returns at once (AC10).
5. **Names**: event `feature.ready` (`ev.FEATURE_READY`), cause `feature_ready` (`READY_CAUSE` in
   `store/human.py`). The cause is not added to `ESCALATION_CAUSES`.

## T-001-01: pm may say `done` when the feature is complete

ACs: AC1, AC2, AC3, AC4. Until T-001-02 lands, an accepted `done` still ends in an escalation; that is fine on
the feature branch.

- `routing.py`: `FINISH = ("pm", "done")`. `target()` returns `HUMAN` for it.
  `allowed_statuses(role, *, finish: bool = False)` adds `done` for `pm` only when `finish` is true.
- `handoff.py`:
  - `instructions(role, subject, statuses)` prints the list it is given.
  - `validate_native` passes `finish=` "subject is a feature" when it lists allowed statuses in an error.
- `ports.py`, `ContextProvider.statuses(role, subject) -> list[str]`:
  - `NullContext`: `allowed_statuses(role, finish=<subject is a feature>)`
  - `CtxkitContext`: `allowed_statuses(role)`, as today
- `orchestrator.py`: both `instructions(...)` calls (`_prompt` and the fix-up prompt) use `ctxp.statuses(...)`.
- `contexts/null.py`: `validate` adds `_finish_errors(project, h)` for a `pm`/`done` handoff:
  - subject is not a feature → "done: only on a feature (FEAT-…)"
  - `open` not empty → "done: open must be empty; questions need needs_human"
  - a task not done → "done: tasks not done: T-001-02 (review), …". Tasks are the stored ones **plus** the ids
    in this handoff's own `refs` and `tasks:`. Extract the id collection and the status lookup from `tasks()`
    so both use the same code.
  - no tasks and the feature's effective status is not `done` → "done: qa has not accepted FEAT-001"
- **Trap**: `EFFECTIVE` maps every system `verify_failed` to `doing`. On a feature without tasks, a failed check
  on a *pm* run would then block `done` for good. For the feature's own status, skip system handoffs whose
  `to_role` is not `dev` or `qa`. Leave the status of tasks as it is.
- `prompts/pm.md`: add `done` → `human`: feature only, every task done, `open` empty, only if listed as allowed
  in this run. Change requests after a finish need **new task ids**: done tasks are not run again.

Tests: done with tasks and without; refused with a task in each other state, with a new task in `tasks:` and in
`refs`, on a task, with `open`; one fix-up run, then a corrected handoff; the pm system-handoff trap; status
list for feature, task and ctxkit; qa `done` still routes to `pm`.

## T-001-02: stop the pipeline and open the ready request

ACs: AC5–AC13. After: T-001-01.

**Context** (`ports.py`, `null.py`, `ctxkit.py`): `finishes(project, worktree, h) -> bool`.
- `NullContext`: `pm`/`done` on a feature, `open` empty, and not `escalation_due(findings)`.
- `CtxkitContext`: always `False`.

**Orchestrator**
- Start of `run_stage`, before `run.planned` and the loop cap: if a `feature.ready` event with this `job.id`
  exists for the subject, return `StageResult(status="done", next_role=human)` with the run and handoff ids of
  that event. Nothing else is emitted.
- After the `after_agent` block, before the handoff is submitted: if `ctxp.finishes(...)`, call `_finish(...)`
  and return its result. Otherwise the current path is unchanged, so a repeated finding still escalates with
  cause `rounds`.
- `_finish`, inside `self.s.store.db.tx()`: `_submit` (or `_accepted` if the agent stored the handoff itself),
  `runs.set_handoff`, `route.decided` (`next_role: human`), then `feature.ready` with data `cause`, `reason`,
  `handoff_id`, `branch`, `worktree`. If `_submit` returns `None`, return `escalated` as today. The result is
  `_human(plan, handoff.id, "done")`; no job is enqueued.
- Reason: `FEAT-xxx is ready for your review and merge (branch ctx/FEAT-xxx)`.
- Keep `route.decided`: the finish counts as a normal visit and does not reset the loop cap (AC7).

**Store** (`events.py`, `sinks.py`, `store/human.py`)
- The sink also calls `open_from_event` for `feature.ready`, in the same transaction as the event.
- `open_from_event`, inside its write transaction:
  - `feature.ready`: do nothing if the project and subject already have a ready request that is open or
    dismissed, or if this `job_id` already has one in any state. Otherwise insert as today.
  - `job.dead`: do nothing if this `job_id` has a ready request in any state.
  - `escalated`: unchanged. An escalation is never dropped.
- A `done` that opens no request (AC11) still emits `feature.ready`: the event says "pm finished", the request
  says "a human should look".

**Human** (`human.py`): add `feature_ready` to `NEEDS_TEXT`. Resume role (`pm`), payload, answers in later
prompts, dismiss, `inbox` and `show` already work; cover them with tests.

**Docs**
- `docs/ARCHITECTURE.md`: §3 `StageResult` status `done`; §6 route, event, request cause, one transaction, native
  context only.
- `docs/OPERATIONS.md`: what a ready request is; merge by hand then `dismiss`, or `answer` with changes; native
  context only.
- Comments on `HumanRequest.cause` (`models.py`) and in `events.py`.

Tests, besides one per AC:
- Crash inside `_finish` (make `open_from_event` raise): no handoff, event or request is left; the re-run ends
  with exactly one request.
- Re-run of the finishing job with the request open, dismissed and answered: no agent call, no job, row unchanged.
  Include a case where the loop cap is already reached.
- Two jobs say `done`, the human answers, the resumed `pm` job **does run the agent** (the case in decision 3).
- `job.dead` of the finishing job with the request open, dismissed and answered.
- `done` with a blocker at 2 rounds → `escalated`, cause `rounds`, no ready request.
- Escalation counts and `visits_without_progress` before and after a finish.
- ctxkit: `pm` prompt and routing as today, no ready request.

## Risks
- **Observers run inside the transaction** in `_finish`, because the sink calls `on_event` hooks on emit.
  `HumanService.answer` already works this way. If the transaction rolls back, observers have seen events that
  were not stored. Keep only the steps listed above inside it: never the agent run, hooks or git.
- **Other context implementations**: two new port methods. Search `tests/` for fakes or wrappers of the context
  and update them.
- **Dismiss is final**: later `done` handoffs on that feature open nothing. This is what the spec asks for;
  say so in OPERATIONS.
