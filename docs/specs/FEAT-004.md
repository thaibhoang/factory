# FEAT-004: Browser UI, part 2 (follow the factory and pause it)

## Context
FEAT-003 (`docs/specs/FEAT-003.md`) built the shell, login, inbox, request view and submit in `ui/`. This feature
adds the feature list, one feature with its timeline, the factory state, and pause/resume. It is UI work only: the
API exists (FEAT-002.AC17-AC20), and its contracts and the business rules stay as they are.

## Actors
- **Owner**: the one human account, in a browser on a phone or a desktop, with touch, mouse or keyboard.
- **Web server**: `factory web`, unchanged.
- **Workers and agents**: change the state the owner watches and write text the owner reads. That text is not
  trusted.

## Decisions to check when you approve this spec
Defaults chosen here. To change one, answer the approval request.
1. The timeline is one list that mixes runs and requests by time (a run by its start, a request by when it was
   opened), not two separate lists.
2. Pause and resume act on one press, without a confirmation dialog: each can be undone by the other. What the
   action does is written next to its button before it is pressed.
3. The compact state always shows paused or not, the outage, the two job counts and the money. The list of running
   jobs opens on demand.
4. While the state has never been read, neither pause nor resume is offered.
5. A run without an end is shown as "not finished", never as "running": the run of a killed worker has no end for
   ever.
6. Role names, models and unknown values are shown as the server sends them.

## Acceptance criteria

### Features
**FEAT-004.AC1: list of one project**
- Given a logged-in owner
- When they open "features" from the navigation and choose a project
- Then they see its features in the server's order (newest first), each with its id (a link to its page), the start
  of its request text, its state, the stages behind the state and its cost
- And a long request text is cut and marked as cut; a feature without one says so
- And the chosen project is in the address, so reload and Back keep it. With no project chosen the view asks for
  one; a single configured project is chosen for the owner
- And loading, no features, a failed load and a failed project list look different from each other, and a server
  refusal (e.g. unknown project) shows its message.

**FEAT-004.AC2: state and stages**
- Given a feature entry
- When it is shown (list or page)
- Then `waiting`, `running`, `queued`, `finished` and `stopped` each appear as their own Vietnamese word, readable
  without relying on colour
- And each stage shows its subject and role (a stage without a role says so)
- And each stage of a waiting feature shows its cause in Vietnamese and links to that request's page
- And `finished` and `stopped` have no stages.

**FEAT-004.AC3: polling**
- Given the list or a feature page is open and visible
- When the factory changes something
- Then it shows without a reload, within the polling interval of the inbox
- And a failed refresh keeps what was shown and says that it may be out of date
- And data of another project or feature is never shown under the chosen one.

### One feature
**FEAT-004.AC4: the feature**
- Given a feature opened from the list or by its address (which names project and feature)
- When the page is shown
- Then it has the id, project, full request text, state with stages (AC2) and cost, and a way back to that
  project's list
- And an unknown feature or project shows the server's message.

**FEAT-004.AC5: timeline**
- Given a feature with runs and requests
- When the page is shown
- Then one timeline lists all of them oldest first, runs and requests visibly different
- And each run has subject, role, model, start, duration, run status, handoff status and cost
- And a run without an end says it is not finished and shows no duration and no cost (not zero); a missing handoff
  status is shown as none
- And each request, open or closed, has subject, cause, state, reason and, if present, its answer or note with who
  closed it and when; a request with no run (e.g. refused for budget) still appears
- And an open request links to its page
- And an empty timeline says so.

### After submit
**FEAT-004.AC6: link to the new feature**
- Given a successful submit
- When the result is shown, also after leaving the view and returning (FEAT-003.AC7)
- Then the `FEAT-…` id is a link to that feature's page in the project it was sent to, even if the form's project
  has changed since.

### Factory state
**FEAT-004.AC7: visible everywhere**
- Given a logged-in owner on any view
- When the state is read, and re-read by polling while the page is visible
- Then a compact area shows: paused or not; the number of running and of queued jobs; money spent today with the
  daily limit
- And the running jobs can be opened from it, each with project, subject and role
- And during an outage it shows the reason and the time when the factory tries again
- And a `null` limit reads as "no limit"; spent and limit both `null` reads as "no cost data", never as zero
- And the login screen shows none of it.

**FEAT-004.AC8: unknown or old state**
- Given the state cannot be read
- When there is no earlier answer, the area says the state is unknown and shows no values and no pause or resume
- And when there is one, it stays, marked as possibly out of date, with its actions usable.

**FEAT-004.AC9: pause and resume**
- Given a known state
- When the factory is not paused, "pause" is offered, saying that running jobs finish and no new job starts
- And when it is paused or has a current outage, "resume" is offered; during an outage it says that it also ends the
  wait (so a factory in an outage and not paused offers both)
- And a press calls the endpoint once, also after a double click; while it is under way it is shown as under way and
  neither action can be sent
- And after success the result is said and the state is re-read; a state read that started before the action does not
  replace what is shown after it.

**FEAT-004.AC10: failed pause or resume**
- Given a pause or resume that fails (server refusal, e.g. a queue that cannot pause, or no clear answer)
- When the failure is shown
- Then it follows FEAT-003.AC8, the shown state is not changed by the attempt, the state is re-read (the action may
  have been applied), and nothing is sent again by itself
- And a 401 leads to the login screen as in FEAT-003.AC7, without sending the action again after login.

### Quality
**FEAT-004.AC11: look and access**
- Given the new views and the state area
- When used at 360 px width or on a desktop, by keyboard, in light or dark mode
- Then FEAT-003.AC9 holds for them; the navigation, defined in its one place, now also offers the features view
- And at 360 px each timeline entry is readable with labelled values, without scrolling the page sideways
- And a long outage reason, request text or answer does not push the rest of the page out of reach by widening it.

**FEAT-004.AC12: untrusted text and policy**
- Given request texts, reasons, answers, outage reasons and other server text with HTML or links
- When it is shown
- Then it is plain text: no element or link is made of it
- And the UI adds no inline style or script, so the built UI runs under the policy of FEAT-003.AC3 (checked by the
  owner in a real browser before approving the merge, on the new views and the state area; `ui/README.md` lists
  them).

**FEAT-004.AC13: no regression, tests, docs**
- Given the change
- When the gate runs
- Then the behaviour of FEAT-003 is unchanged apart from AC6, AC7 and AC11 here, tests cover AC1-AC12, and no
  package, lock or tool configuration file and no API or business rule has changed
- And `ui/README.md` and `docs/OPERATIONS.md` describe the new views and actions.

## Notes for the plan
- About three tasks. Suggested: (1) API types and calls, routes, feature list; (2) feature page with timeline, and
  the link after submit; (3) state area with pause/resume, docs. (2) and (3) can follow (1) in parallel.
- Reuse: navigation and views `ui/src/views/index.tsx`; routes `ui/src/lib/route.ts`; polling `POLL` in
  `ui/src/components/query.ts`; `ui/src/lib/format.ts`, `ui/src/lib/labels.ts`, `PlainText`, `ErrorNote`, `Page`;
  the shell is `ui/src/components/Shell.tsx`. FEAT-003's drafts and send states are in `ui/src/lib/workspace.ts`.
- Response shapes: `HumanService.features`, `feature`, `state`, `_state`, `_runs` (`src/factory/human.py`),
  `HumanRequest` and `DaySpend` (`src/factory/models.py`). Pause and resume answer `{"paused": bool}`
  (`src/factory/web/api.py`). Run statuses: `running` (column default), `ok`, `error`, `timeout`, `killed`,
  `budget`.
- AC6: the submit result is `{feature}` only, so the UI has to keep the project it sent.
- Every task card must carry this rule: "dev and qa may run `npm ci` in `ui/` to test, but must delete
  `ui/node_modules` and `ui/dist` as the last step before their handoff (otherwise the gate breaks)."

## Out of scope
- Charts, transcripts, logs and diffs.
- Cancelling or reordering jobs, merging, settings.
- Remote access, websockets.
- Whether a worker process is alive.
- Any change to the API or business rules.

## Open questions
None.
