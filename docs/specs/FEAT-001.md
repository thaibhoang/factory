# FEAT-001: Give a feature a real end

## Context
`pm` is told to "close the feature when every task is done" (`src/factory/prompts/pm.md`), but `ROUTES`
(`src/factory/routing.py`) gives it no closing status. At the join it can only open more work or answer
`needs_human`, which is recorded as an incident: `escalated` event, escalation metrics, loop cap reset.

This feature adds a normal end: `pm` says `done`, the pipeline stops, and the human gets a
"ready for your review and merge" request for the feature branch.

## Actors
- **pm agent**: declares the feature finished.
- **Human**: reads the inbox, merges by hand and dismisses, or answers with change requests.
- **Factory** (orchestrator, native context, store): checks the claim, stops the pipeline, opens the request.

## Terms
- **Finished feature**: a feature on which a valid `pm` handoff with status `done` was accepted.
- **Ready request**: the inbox entry a finished feature opens. It has its own `cause`, different from every
  value in `ESCALATION_CAUSES` and from `dead`. This spec calls it `feature_ready`; the final name is a
  technical choice.
- **Every task done**: `context.tasks(feature)`, plus any task id in the handoff's own `refs` and `tasks:`,
  all have status `done`. A feature with no tasks (built as one unit) counts as done when the latest effective
  status of the feature itself is `done` (`EFFECTIVE` in `src/factory/contexts/null.py`), i.e. qa accepted it
  and no later dev/gate/qa handoff moved it back.

## Acceptance criteria

### Saying `done`
**FEAT-001.AC1: accepted when complete**
- Given native context and a feature whose tasks are all done
- When `pm` hands off `status: done`, `to: human` on that feature
- Then the handoff is valid and accepted, on the first run, without a fix-up run.
- And the same holds for a feature without tasks once qa said `done` on the feature.

**FEAT-001.AC2: refused when too early**
- Given a feature with at least one task that is not done, or a feature without tasks that qa has not accepted
- When `pm` hands off `done`
- Then validation fails with an error that names the unfinished tasks (or says qa has not accepted the feature)
- And `pm` gets the usual single fix-up run with that error; a corrected handoff continues normally.
- And a `done` that declares a new, unfinished task in its own `tasks:` or `refs` is refused the same way.

**FEAT-001.AC3: only pm, only on a feature, no open questions**
- Given native context
- When `pm` hands off `done` on a task (`T-…`), or `done` with a non-empty `open`
- Then validation fails with an error that says why (questions need `needs_human`).
- And qa `done` keeps its current meaning and route (`pm`).

**FEAT-001.AC4: pm is told about it only where it works**
- Given a `pm` run
- When the prompt is built
- Then "Allowed status" lists `done` for a feature under native context, and does not list it for a task or
  under ctxkit.
- And `prompts/pm.md` explains `done` (→ `human`, feature only, every task done, only if listed as allowed in
  this run) and that change requests after a finish need new task ids, because done tasks are not run again.

### Stopping and asking for review
**FEAT-001.AC5: the pipeline stops**
- Given an accepted `done` on a feature
- When the stage ends
- Then no job is enqueued, the job completes, and the stage result is `done`, not `escalated`.

**FEAT-001.AC6: the inbox shows a ready request**
- Given a finished feature `FEAT-xxx`
- When the human runs `factory inbox` (plain or `--json`) or `factory show <request>`
- Then exactly one open request exists for it, with cause `feature_ready`, role `pm`, and a reason that says it
  is ready for your review and merge and names the branch `ctx/FEAT-xxx`.

**FEAT-001.AC7: it is not an escalation**
- Given a finished feature
- When events, metrics and the loop cap are read
- Then no `escalated` event was emitted; `escalation_rate` and `escalations_by_cause` have the same escalation
  counts as before the finish; and visits without progress on the feature are not reset.
- And the finish is visible as its own event in the store, separate from `feature.done` (which keeps its
  meaning: the join started). The event and the request are written in one transaction.

### What the human does
**FEAT-001.AC8: dismiss**
- Given an open ready request
- When the human runs `factory dismiss <request> [note]`
- Then the request closes as `dismissed`, no job is enqueued, and the inbox no longer shows it.

**FEAT-001.AC9: answer with change requests**
- Given an open ready request
- When the human runs `factory answer <request> "<changes>"`
- Then the request closes as `answered`, one `pm` job is enqueued on the feature, and that run and every later
  stage of the feature and its tasks see the text in the prompt.
- And an empty answer is refused and leaves the request open.
- And when the new work is done and `pm` says `done` again, a new ready request opens.

### Once only
**FEAT-001.AC10: re-run after a crash**
- Given a `pm` job that opened a ready request and crashed before it completed
- When the job runs again, whether the request is still open, was dismissed or was answered
- Then no second request opens, no job is enqueued, no agent run starts, and the existing request is unchanged.
- And if the crash came after the handoff was stored but before the request was opened, the re-run ends with
  exactly one ready request.

**FEAT-001.AC11: one per finished feature**
- Given a feature with a ready request that is open or dismissed
- When another `pm` job on that feature says `done`
- Then no second ready request opens. Only an `answer` allows a new one.
- And a `job.dead` event of the job that finished the feature does not turn its open ready request into a
  `dead` one.

### Unchanged
**FEAT-001.AC12: ctxkit**
- Given a project with `context: ctxkit`
- When `pm` runs
- Then allowed statuses, validation and routing are as today: `done` is not offered, ctxkit's own contract
  still decides, and no ready request opens.

**FEAT-001.AC13: documentation**
- Given the change is merged
- When someone reads `docs/ARCHITECTURE.md` §6 and `docs/OPERATIONS.md`
- Then they find the new route, event and request cause, what the human does with a ready request, and that
  this works with native context only.

## Rules and notes for the plan
- `NullContext.route` returning `human` always becomes an escalation today (`src/factory/orchestrator.py:259`),
  so `done` needs its own branch. The existing repeated-finding escalation still wins over `done`.
- `allowed_statuses(role)` is shared by all contexts and subjects (`src/factory/handoff.py:158`); adding `done`
  to `ROUTES` alone would offer it to ctxkit and on tasks (AC4, AC12).
- The unique index on open requests is per `job_id`, and `open_from_event` overwrites on conflict
  (`src/factory/store/human.py:46`). That alone does not satisfy AC10 and AC11 once a request is closed.
- "Merged" needs no new check: with worktrees, the queue already holds a `pm` job on a feature until its tasks
  are merged (`hold_reason` in `src/factory/queue/sqlite.py`).
- Since the finish does not reset the loop cap, repeated change requests on a feature without tasks can reach
  `max_visits_without_progress`. That is the normal cap: the human answers that escalation and work resumes.
- Size: one task, or two at most (finish + request; docs can go with either).

## Out of scope
- `done` for ctxkit projects: its contract file lives in another repo. Follow-up there.
- Automatic merge, push or pull request; checking that the human really merged.
- Web UI; new CLI commands.
- Dropping or cancelling a task so that a feature can finish without it (`pm` still uses `needs_human`).
- Reopening a dismissed feature.
- Eval harness outcomes: it already stops at qa `done`.

## Open questions
None.
