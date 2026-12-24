# FEAT-003 technical plan: browser UI, part 1

Spec: `docs/specs/FEAT-003.md`. No migration, no new config, no new package, no change to the API contracts. No ADR
(nothing here is hard to reverse). Library behaviour named below was read in the installed versions.

## Tasks

| Task | What | ACs | After |
|---|---|---|---|
| T-003-01 | server: pages, policy, no-build page, docs | AC1–AC5, AC19, AC20 | – |
| T-003-02 | UI logic without screens: API client, session, workspace, routes | AC6, AC7, AC8, AC18, AC19 | – |
| T-003-03 | UI shell: login, navigation, shared components, placeholder views | AC6–AC9, AC19 | 02 |
| T-003-04 | inbox | AC9–AC11, AC14, AC19 | 03 |
| T-003-05 | files to review, Markdown (the component) | AC9, AC13, AC14, AC19 | 03 |
| T-003-06 | request page, with the files to review mounted, and decisions | AC7–AC9, AC11–AC16, AC19 | 03 |
| T-003-07 | new request | AC7–AC9, AC17–AC19 | 03 |

01 and 02 can run at the same time, then 04 to 07. No task is `[trivial]`. Cards:

```yaml
- id: T-003-01
  acs: [FEAT-003.AC1, FEAT-003.AC2, FEAT-003.AC3, FEAT-003.AC4, FEAT-003.AC5, FEAT-003.AC19, FEAT-003.AC20]
  code: [src/factory/web/pages.py, src/factory/web/guard.py, src/factory/web/app.py, src/factory/web/cli.py,
         src/factory/review.py, tests/web/test_pages.py, tests/web/test_guard.py, tests/web/test_serve.py,
         tests/test_review.py, docs/OPERATIONS.md, docs/ARCHITECTURE.md, README.md, ui/README.md]
  after: []
- id: T-003-02
  acs: [FEAT-003.AC6, FEAT-003.AC7, FEAT-003.AC8, FEAT-003.AC18, FEAT-003.AC19]
  code: [ui/src/lib/**, ui/src/test/server.ts]
  after: []
- id: T-003-03
  acs: [FEAT-003.AC6, FEAT-003.AC7, FEAT-003.AC8, FEAT-003.AC9, FEAT-003.AC19]
  code: [ui/src/App.tsx, ui/src/App.test.tsx, ui/src/main.tsx, ui/src/index.css, ui/src/components/**,
         ui/src/views/**, ui/src/test/render.tsx]
  after: [T-003-02]
- id: T-003-04
  acs: [FEAT-003.AC9, FEAT-003.AC10, FEAT-003.AC11, FEAT-003.AC14, FEAT-003.AC19]
  code: [ui/src/views/inbox/**, ui/src/App.test.tsx]
  after: [T-003-03]
- id: T-003-05
  acs: [FEAT-003.AC9, FEAT-003.AC13, FEAT-003.AC14, FEAT-003.AC19]
  code: [ui/src/views/review/**]
  after: [T-003-03]
- id: T-003-06
  acs: [FEAT-003.AC7, FEAT-003.AC8, FEAT-003.AC9, FEAT-003.AC11, FEAT-003.AC12, FEAT-003.AC13, FEAT-003.AC14,
        FEAT-003.AC15, FEAT-003.AC16, FEAT-003.AC19]
  code: [ui/src/views/request/**]
  after: [T-003-03]
- id: T-003-07
  acs: [FEAT-003.AC7, FEAT-003.AC8, FEAT-003.AC9, FEAT-003.AC17, FEAT-003.AC18, FEAT-003.AC19]
  code: [ui/src/views/submit/**, ui/src/App.test.tsx]
  after: [T-003-03]
```

## T-003-01: server

**One branch decides both** who needs a session and who answers, so the two cannot disagree. In `Guard._handle`, after
the `Host` and `Origin` checks: `is_api(scope["path"])` (equal to `/api` or starts with `/api/`) → session, body and
FastAPI, as today; anything else → `pages`, a second ASGI app, without session or body reading. The path is the one
uvicorn has decoded once; do not decode again. FastAPI never sees another path, so it needs no catch-all route (one
would also shadow the routes that `tests/web/test_guard.py` adds later).

- `Guard(app, auth, *, host, pages)`; `create_app(svc, auth, *, host, ui: Path | None = None)`. `None` = no build, so
  existing tests never touch a real `ui/dist`. `cli.py` passes `ui_dir()`.
- `reply` in the guard also sets, on every answer:
  `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; connect-src 'self';
  base-uri 'none'; form-action 'none'; frame-ancestors 'none'`.

**`web/pages.py`**
- `ui_dir()`: from `factory.__file__`, the root is two levels above the package. It counts only when the package's
  parent is named `src` and the root has `pyproject.toml` and `ui/package.json`; otherwise `None`.
- `Pages(ui)`: GET and HEAD only, else 404. `/` → `index.html`, looked up at every request, so no restart is needed
  after a build; missing → the no-build page (200, `lang="vi"`, a constant without inline style or script, no absolute
  path: nobody has logged in yet).
- Other paths: any segment that is empty, `.` or `..`, or that holds a NUL or a backslash → 404, before touching the
  disk. Then read through the shared function below; any reason → 404, `ValueError` too. Read in the threadpool.
- 404 is `error(404, "not_found", …)`. Content types come from a small fixed table by suffix (`mimetypes` depends on
  the machine); unknown → `application/octet-stream`.
- Not Starlette's `StaticFiles`: it answers 401 for an unreadable file, raises on a link loop and normalizes `..`.

**`review.py`**: split `read_text` into `read_bytes(root, rel, *, limit) -> (bytes | None, reason | None)` (path,
descriptor and size checks, unchanged) and the decoding. Pages use it with a limit of 16 MiB.

**Tests**: build in `tmp_path`. `/` and assets without a session, with types; `/api`, `/api/x`, `/api%2Fsession` →
401; `//api/session`, `/API/session` → 404; `..`, `%2e%2e`, `%2F`, `//`, absolute, NUL, link to a file and to a
directory outside, link loop, directory → 404; POST `/` without and with the right `Origin` → 403, 404; policy, `no-store` and
`nosniff` on 200, 400, 401, 403, 404 and 500; build appears after the start; `ui_dir()` for a checkout, for
site-packages and from another current directory.
In `test_guard.py`, the five rows outside `/api` (from `("GET", "/")` on) move to a test that expects 404 or the page;
`test_the_host_option_adds_only_itself` asks for `/api/session`. Do not lower the number of assertions in the file.

**Docs**: OPERATIONS "Web API" becomes "Web UI and API" (build, open, then the API; "a browser UI comes later" goes).
ARCHITECTURE §8: group 5 also owns `ui/src/**`; §9: drop the web UI, keep what is still out. README command table.
`ui/README.md`: build and open, and the owner's check of AC3: build, `factory web`, open the console, then every view,
an `approve_spec` request with tables and links, the dismiss dialog, 360 px width, light and dark.

## T-003-02: logic

All in `ui/src/lib/`, no JSX. Stores are plain classes with `subscribe` and an immutable snapshot, read with
`useSyncExternalStore`. `erasableSyntaxOnly` forbids enums and constructor parameter properties.

**`api.ts`**: types of all answers used, and `send(method, path, body?)`. It returns parsed JSON (nothing for 204) or
throws `ApiError`: `{kind: "server", status, code, message, data, retryAfter}` only for a well-formed
`{"error": …}` body, else `{kind: "no_answer", status?}` (no response, other body, unreadable 2xx, 90 s timeout).
`isUnclear(e)` = `no_answer` or status ≥ 500. Encode every path part.

**`session.ts`**: state `checking | unreachable(error) | out(expired) | in(epoch)`; `epoch` grows with each login.
- `start()`: `GET /api/session`; 401 → out; another failure → unreachable, with a retry.
- `call(…)`: used for everything except login, logout and start. A 401 → `out(expired)`, but only if the epoch is
  still the one the call started with: a late answer from the old session must not end the new one.
- `logout()`: success **or 401** → `workspace.reset()` and out. Any other failure → nothing changes, error returned.

**`workspace.ts`**: what the owner typed and sent; lives above the views and above the login screen.

```ts
type Send<R> = { state: "idle" } | { state: "sending"; action: string }
  | { state: "done"; action: string; result: R } | { state: "failed"; action: string; error: ApiError }
type DecisionDraft = { answer: string; budget: string; approveNote: string; dismissNote: string }
type Attempt = { project: string; text: string; key: string; unclear: boolean }

decision(id): { draft: DecisionDraft; send: Send<Decided> }
submission(): { draft: { project: string; text: string }; send: Send<Submitted>; attempts: readonly Attempt[] }
editDecision(id, patch); editSubmission(patch)            // ignored while sending
decide(id, action, sentFields, call): Promise<void>       // never rejects; the result is in `send`
submit(project, text, call: (key, text) => Promise<Submitted>): Promise<void>
duplicateRisk(project, text): boolean                     // the warning of AC18
reset()                                                   // logout: drafts, results, attempts
```

- `sending` is set synchronously before `call`, so a second click does nothing even before a render. `decide` also does
  nothing after `done` or after `already_closed`.
- Success of `decide` clears **only `sentFields`**: an answer typed before approving stays visible (AC16).
- `reset()` raises a generation number; a send that ends in an older generation is dropped.
- A 401 makes the send `failed`; nothing is repeated after login.
- Attempts: `submit` trims the text, sends the trimmed text and looks for an attempt with the same project and text: its
  key is used again, else a new key (16 bytes of `crypto.getRandomValues`, hex). The server compares stripped text,
  so changed outer whitespace must not make a second feature. `unclear` is sticky: a clear refusal later does not
  prove that the first send created nothing. Success empties the draft and drops all attempts.
- `duplicateRisk`: some attempt is unclear and the given pair is not itself an unclear attempt.

**`route.ts`**: `#/inbox`, `#/inbox?project=x`, `#/requests/{id}`, `#/new`; empty = inbox; else, malformed `%`
included, `unknown`. `parse`, `href`, `useRoute`. **`format.ts`**: age, date and time, wait, USD, `featureOf(subject)`
(`T-003-01` → `FEAT-003`), `useNow`. **`labels.ts`**: Vietnamese names of the 9 `ESCALATION_CAUSES`
(`orchestrator.py`), `dead`, `approve_spec`, `feature_ready`; an unknown cause as is.

**`services.ts`**: `createServices()` → `{session, workspace, api}`, where `api` has one typed function per endpoint.
**`test/server.ts`**: a fake `fetch` by `"METHOD /path"`, with recorded calls and answers a test can hold back.

Tests: both stores and the client without React: double send, edit while sending, logout during a send, a late 401,
several unclear pairs and back to the first.

## T-003-03: shell

- `App` takes `services` as a prop. Signed out → login screen in place of the views; the address stays. The signed-in
  part is keyed by `epoch` and creates its **own `QueryClient`**: loaded data goes away with it, and late answers land in
  a client nobody reads.
- Query defaults: `retry: false`, `networkMode: "always"` (the default holds calls back while the browser is offline,
  also to 127.0.0.1), `staleTime: 0`. `POLL = { refetchInterval: 10_000 }`; the library already stops it while the page is
  hidden. Sends go through the workspace, never through `useMutation`.
- `views/index.tsx`: the one list of views (route, component, navigation label or none). FEAT-004 adds there.
- Placeholders with final names and props, so that 04 to 07 each touch one directory: `inbox/InboxView` (`project`),
  `request/RequestView` (`id`), `submit/SubmitView`, `review/ReviewFiles` (`review`).
- **Contract of `ReviewFiles`**, kept by the placeholder and by T-003-05, so that the test of T-003-06 passes with either:
  prop `review: Review` (never null); a `<section>` with the accessible name `Tệp cần duyệt`; in it one heading per
  file whose accessible name is exactly the relative path, and `review.error` as text when set. It uses no services
  and no query. The placeholder does just this, without the file texts.
- `components/`: `ErrorNote` (Vietnamese title, then the server's message or the "no answer" text), `PlainText`
  (`pre-wrap`, breaks long words), `ErrorBoundary` (optional fallback), `Page` (one `h1`, focused after a change of
  address, never after a refresh).
- Login: wrong password; blocked, with the time counting down from `Retry-After`; one call at a time.
- Never use `href="#…"` for a jump inside the page: it would change the route.
- `test/render.tsx`: `renderApp(address, answers)`. Tests of 04, 06 and 07 go through the whole `App`; 05 does not.

## T-003-04: inbox
- `GET /api/requests` with the project in the query key and no placeholder data (another project's list must not show).
  The project select changes the address; an unknown project in the address stays visible as an option.
- Server order is oldest first: do not sort. Failed refresh with data → list plus "may be out of date"; without data →
  error. A failed project list must not hide the inbox.
- Reason is `PlainText`; the entry links to `#/requests/{id}`.
- `ui/src/App.test.tsx`: only the logout-failure test may change: add `json([])` mocks for `GET /api/requests` and
  `GET /api/projects`, and the `json` import. Assertions stay as they are.
- **Before handoff (dev and qa):** `npm ci` in `ui/` is allowed for testing; the last step before the handoff is
  `rm -rf ui/node_modules ui/dist`. Do not change `.gitignore`, the verify block or the package files for this.

## T-003-05: files and Markdown
- Replaces the placeholder `ReviewFiles` and keeps its contract (T-003-03). Tests render `<ReviewFiles review={…} />`
  directly, never through `App` or `RequestView`: T-003-06 mounts it, in parallel.
- `react-markdown` with `remark-gfm`; no `rehype-raw`, no `skipHtml` (raw HTML then shows as text). Files over 200 kB open
  in the source view, and an `ErrorBoundary` falls back to the source: a hostile file must not take the page down.
- `urlTransform` returns the address unchanged (the default blanks unsafe ones, and we must show them). So the `a` and
  `img` components are the only gate: `img` → text with description and address; `a` → a link only if it matches
  `^https?://` or `^mailto:` (any case) **and** `new URL` accepts it. `http:foo` is relative to this server: text.
  Show `URL.href`, which reveals look-alike host names. `target="_blank"`, `rel="noopener noreferrer"`.
- Footnote links (`#user-content-…`) thus become text. Set `footnoteLabel` and `footnoteBackLabel` in Vietnamese.
- Table alignment arrives as a `style` prop: map it to classes in `th` and `td`. Do not pass `node` to the DOM. Tables
  and `pre` scroll in their own box.
- Memoize by text: the page is read again every 10 s. Paths and reasons are text; the five reasons get Vietnamese names.
- **Before handoff (dev and qa):** `npm ci` in `ui/` is allowed for testing; the last step before the handoff is
  `rm -rf ui/node_modules ui/dist`. Do not change `.gitignore`, the verify block or the package files for this.

## T-003-06: request page
- Polls until the request is closed. **Drafts are keyed by `request.id` of the answer, not by the address**, which may be
  an abbreviated id.
- No actions when the data says closed, **or** `send` is `done`, **or** it failed with `already_closed`: a poll started
  before the decision may still say open. Show how it was closed from the data, else from the `data` of the 409.
- Closed with unsent text → show it read-only. After every decision, invalidate the inbox and this request.
- Budget: trim; empty → none; `^\d+([.,]\d{1,2})?$` and finite, else not sent. Without the finite check 400 digits
  become `Infinity`, which JSON turns into `null`: "no budget".
- Whether text is required is the server's rule: send and show its message.
- Dismiss: the note is on the page; a native `<dialog>` only asks for confirmation. jsdom has no `showModal`: stub it
  in the test, not in the configuration.
- Questions are in `request.data.questions` (may be missing). Use `review`, not `to_review` or `worktree`.
- **Mounts `ReviewFiles`** (AC13) whenever `review` is not null, open or closed: the server sends it only for
  `approve_spec`. Do not edit `views/review/`. Test through `App`: an `approve_spec` request shows the section
  `Tệp cần duyệt` with a heading for every path; one with `review.error` shows the error; another cause (`review: null`)
  has no such section. Assert only the contract of T-003-03, not file texts, and use `.txt` files in the answer, so the
  test passes before and after T-003-05 is merged.
- **Before handoff (dev and qa):** `npm ci` in `ui/` is allowed for testing; the last step before the handoff is
  `rm -rf ui/node_modules ui/dist`. Do not change `.gitignore`, the verify block or the package files for this.

## T-003-07: new request
- A single configured project is preselected without writing it into the draft; the attempt gets the effective one.
- The `FEAT-…` id stays visible until the next send. The warning follows `duplicateRisk` while typing; it does not block.
- Tests: double click, lost answer then same text, changed text, changed back, 5xx, 401 then login, leaving and coming
  back during a send.
- `ui/src/App.test.tsx`: only the test `login shows the view of the address` may change, and only its last line: take the
  body of the `/api/login` call (`server.calls.find((c) => c.path === "/api/login")?.body`), not of the last call, since
  the new request view reads data after login. The expected value stays.
- **Before handoff (dev and qa):** `npm ci` in `ui/` is allowed for testing; the last step before the handoff is
  `rm -rf ui/node_modules ui/dist`. Do not change `.gitignore`, the verify block or the package files for this.

## Risks
- **The policy is proven only by the owner's check** (decision 7). Known sources of violations are excluded: no Radix
  dialog, no inline style, no `data:` assets (`assetsInlineLimit: 0`).
- **Layout (AC9) cannot be tested in jsdom**: the owner looks at 360 px during the same check.
- **`eslint-plugin-react-hooks` 7** rejects `setState` directly in effects and `Date.now()` in render: use the stores
  and `useNow`. New `eslint-disable` or `@ts-` comments fail the gate.
- **Polling a spec request runs git and reads its files** every 10 s per open page. Accepted for one user.
- uvicorn answers a malformed HTTP request itself, without our headers. No browser sends one.
- Shared code is fixed after 03. If 04 to 07 need a change there, report it instead of editing another task's files.
