# FEAT-003: Browser UI, part 1 (log in, inbox, decide, submit)

## Context
FEAT-002 gave the factory a web API with a login (`src/factory/web/`), and `ui/` holds an empty React skeleton.
This feature makes the two usable together: `factory web` serves the built UI, and the owner reads the inbox,
decides on requests and submits work from a browser. API contracts and business rules (`HumanService`) stay as
they are.

## Actors
- **Owner**: the one human account, in a browser on a phone or a desktop, with touch, mouse or keyboard.
- **Web server**: `factory web`.
- **Agents**: write the text the owner reads (reasons, questions, findings, spec files). That text is not trusted.
- **Other web pages and programs** on the machine: not trusted (as in FEAT-002).

## Decisions to check when you approve this spec
Defaults chosen here. To change one, answer the approval request.
1. The build is found at `ui/dist` of the factory's own source checkout, never relative to the current directory
   (that may be a project agents write to). An installation without the checkout counts as "no build".
2. Each view has its own address in the URL fragment (`#/…`), so reload and Back work and the server needs no
   fallback to `index.html`.
3. The inbox is re-read every 10 seconds while the page is visible.
4. Markdown images are never loaded, not even from this server. Links show their target, and only `http`, `https`
   and `mailto` links can be followed.
5. If a submit got no clear answer and the owner then changes the text or project, the next send is a new feature
   (new key); the UI warns that the earlier one may have been created.
6. FEAT-002.AC8 is narrowed: the session is needed for `/api` paths only.
7. The gate has no browser, so the real-browser policy check of AC3 is done by hand, by you, before you approve the
   merge.
8. A budget accepts a dot or a comma as the decimal mark, at most two decimals and no thousands separators, so
   `1.000` is refused rather than guessed.

## Acceptance criteria

### Serving the UI
**FEAT-003.AC1: the page loads without a session**
- Given a build and no session
- When a browser opens `/` and loads the files the page names
- Then it gets them, each with the content type of its kind
- And `/api/login` works, and every other path that is `/api` or starts with `/api/`, unknown ones included,
  answers 401 as before
- And outside `/api` only `/` and files of the build are answered; anything else is 404 (403 first, if a
  state-changing request fails the `Origin` check).

**FEAT-003.AC2: the checks stay**
- Given any path, page and assets included
- When the `Host` name is not allowed, or a state-changing request has a wrong or missing `Origin`
- Then it is refused as in FEAT-002.AC9 and AC10
- And every answer still carries `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

**FEAT-003.AC3: content security policy**
- Given any answer of the server
- When it arrives
- Then its `Content-Security-Policy` allows scripts, styles, images, fonts and connections from the same origin at
  most, nothing by default, no `unsafe-inline`, `unsafe-eval` or `data:`, no framing, no `<base>`, no native form
  submission
- And the built UI works under it in a real browser: no violation on any view, dialogs included. Verified by the
  owner before approving the merge: build, run `factory web`, open every view and the dismiss dialog with the
  browser console open, and see no policy violation. `ui/README.md` lists these steps; automated tests cover the
  header only.

**FEAT-003.AC4: only the build is served**
- Given a request path with `..`, encoded or repeated separators, an absolute path, a NUL, or a link in the build
  that resolves outside it
- When it is requested without a session
- Then no file outside the build directory is returned, and no directory is listed.

**FEAT-003.AC5: no build**
- Given there is no build
- When the owner starts `factory web`
- Then it starts and the API works
- And opening `/` shows a page, in Vietnamese and within the same policy, that says how to build the UI
- And after building, a reload shows the UI without a restart.

### Shell
**FEAT-003.AC6: log in and out**
- Given no session
- When the owner opens any address of the UI
- Then they see the login screen, and after the right password the view of that address
- And a wrong password shows a clear message
- And a blocked login (429) says so with the time still to wait (from `Retry-After`)
- And "log out" ends the session, returns to the login screen and discards loaded data, typed text and submit keys
- And if the logout call fails, other than with 401 (the session is already gone), the UI stays logged in, keeps
  data and typed text, and says that the logout did not happen.

**FEAT-003.AC7: the session expires**
- Given the owner has typed into a form (answer, note, budget or new request)
- When any call, polling included, gets 401
- Then the login screen appears and no loaded data stays visible
- And after logging in again the same view still holds the typed text and the submit key
- And the failed action is not sent again by itself. Text lost by reloading the page is accepted.
- And moving between views inside the app (links, Back, a changed address) keeps them too: each request has its own
  drafts (never shown on another request) and the new-request form keeps its project, text and key, until a
  successful send or logout
- And a send still under way when the owner leaves a view is still shown as under way on return, cannot be sent a
  second time meanwhile, and its result (e.g. the `FEAT-…` id and an empty form) is shown there.

**FEAT-003.AC8: errors**
- Given a call that fails
- When the UI shows the failure
- Then it shows the server's `error.message`, with a Vietnamese heading or context
- And if no such answer came (server down, other body), it says so in Vietnamese
- And typed text stays, and no decision or submit is retried by itself.

**FEAT-003.AC9: navigation and look**
- Given a logged-in owner
- When they use the UI at 360 px width or on a desktop, in the system's light or dark mode
- Then everything is readable and usable without scrolling the page sideways (wide code and tables scroll in their
  own box)
- And every action works by keyboard, with visible focus and labelled fields
- And all text the UI itself writes is Vietnamese
- And the navigation offers only views that exist (inbox, new request), defined in one place where FEAT-004 adds
  its own.

### Inbox
**FEAT-003.AC10: list**
- Given open requests
- When the owner opens the inbox, for all projects or one chosen project
- Then they see them oldest first, each with its kind (`cause`, in Vietnamese; an unknown one as is), project,
  subject (for a task, also its feature), age and reason
- And an empty inbox, loading and a failed load look different from each other.

**FEAT-003.AC11: polling**
- Given the inbox is open
- When a request is opened or closed elsewhere
- Then the list changes without a reload
- And a failed refresh keeps the last list and says that it may be out of date.

### One request
**FEAT-003.AC12: what is needed to decide**
- Given a request opened from the inbox or by its address
- When the page is shown
- Then it has, from `GET /api/requests/{ref}`: kind, project, subject, the stage that stopped and the one that
  resumes, reason, questions, the feature request, the last handoff, open findings, earlier answers and the
  feature's cost
- And an unknown id shows the server's message
- And a background refresh never clears what the owner typed.

**FEAT-003.AC13: files to review**
- Given an `approve_spec` request
- When the page is shown
- Then every file in `review.files` is listed with its relative path; Markdown files are rendered (with tables and
  lists), others shown as plain text
- And the owner can see the unrendered source of a Markdown file, so that nothing in it is hidden from them
- And a file without text says why (outside, missing, not a file, not text, too large)
- And `review.error` is shown when the files cannot be listed.

**FEAT-003.AC14: untrusted text**
- Given agent text with raw HTML, `<script>`, event handlers, images, or `javascript:`, `data:` or relative links
- When it is shown
- Then raw HTML appears as text or not at all (the source view of AC13 always has it), and no element is made of it
- And showing it loads and runs nothing: an image is shown as its description and address
- And only `http`, `https` and `mailto` links are links; they show their target and open in a new tab with no
  referrer and no access to the UI
- And text outside spec files is shown as plain text.

**FEAT-003.AC15: decide**
- Given an open request
- When the owner answers it (text, optional extra budget), approves it (optional note; offered only for
  `approve_spec`) or dismisses it (optional note)
- Then the matching endpoint is called once, also after a double click, and the page shows the result, with the
  resumed role and job if any
- And a refusal (e.g. empty text where one is needed, budget not positive) shows the server's message and keeps
  the input
- And the extra budget, trimmed, is empty (no extra budget) or digits with an optional dot or comma and one or two
  decimals (`5`, `2.5`, `2,50`); anything else (`1.000`, `1,000.5`, `-1`, `abc`) is not sent, neither as a number
  nor as "no budget", and the UI says what format is expected
- And dismissing first asks for confirmation and says it is final; cancelling sends nothing.

**FEAT-003.AC16: decided already**
- Given a request that is closed
- When the owner sends a decision (409 `already_closed`), opens it, or has it open while a refresh (polling, or
  after logging in again) finds it closed
- Then the page shows how it was closed (state, answer or note, by whom, when) and offers no actions
- And any text or budget typed for it and not sent successfully stays visible, so it can be copied.

### Submit
**FEAT-003.AC17: new request**
- Given a session
- When the owner chooses a configured project, writes a request and sends it
- Then the feature is created and its `FEAT-…` id is shown, and the form is empty for the next one
- And an empty text is not sent.

**FEAT-003.AC18: one feature per form**
- Given a filled-in form
- When it is double clicked, or sent again after an error, a lost answer or a new login
- Then the same key is used while project and text are unchanged, so at most one feature is created
- And a changed project or text, or the next form after success, gets a new key (decision 5)
- And after a send with no clear answer (no response, a response without the server's error body, or any 5xx),
  changing the project or text shows, before the next send, a warning that the earlier request may already have
  been created and that sending now may create a second one. Restoring exactly the sent project and text removes
  the warning and uses the earlier key.

### Tests and documentation
**FEAT-003.AC19: tests**
- Given the change
- When the gate runs
- Then tests cover the server behaviour (AC1-AC5) and the UI behaviour (AC6-AC18), without needing a real
  `ui/dist`, and no package, lock or tool configuration file has changed.

**FEAT-003.AC20: documentation**
- Given the change is merged
- When someone reads `docs/OPERATIONS.md`, `docs/ARCHITECTURE.md` §9 and `ui/README.md`
- Then they find how to build the UI and open it, and nothing there still says there is no frontend.

## Notes for the plan
- The guard (`src/factory/web/guard.py`) asks for a session on every path except login: exempt by "not `/api`",
  on the same decoded path the router sees. Make the build directory a parameter of `create_app` for tests.
- Radix dialogs add `<style>` elements (scroll lock), which the policy blocks: prefer the native `<dialog>`.
- `crypto.randomUUID` exists only in secure contexts; `crypto.getRandomValues` works under any `--host`.
- Response shapes: `HumanService.details` and `submit_once` (`src/factory/human.py`), `HumanRequest` and
  `Handoff.to_note` (`src/factory/models.py`), errors `{"error": {code, message, data}}`
  (`src/factory/web/errors.py`), file reasons (`src/factory/review.py`). `details.to_review` holds absolute
  paths: use `review`.
- Suggested split: (1) server: static files, policy, no-build page, server docs; (2) UI shell: API client and
  types, login, session expiry, navigation, one placeholder file per view; then in parallel (3) inbox,
  (4) request view and Markdown, (5) submit. (1) and (2) are independent. Give each view its own files, its
  Vietnamese strings included.

## Out of scope
- FEAT-004: feature list, timeline, factory state, pause and resume.
- Remote access, TLS, websockets, more accounts, transcripts and diffs.
- A language switch or a theme switch; offline use; keeping drafts across a page reload.
- Shipping the build inside the Python package; building the UI from `factory web`.

## Open questions
None.
