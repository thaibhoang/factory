# FEAT-002 technical plan: web API with login

Spec: `docs/specs/FEAT-002.md`. Two migrations (`005`, `050`), no new config, no ADR (nothing here is hard to
reverse). The extras `web` and `dev` are already in `pyproject.toml`.

## Tasks

| Task | What | ACs | After | Files |
|---|---|---|---|---|
| T-002-01 | service: error kinds, submit key, spec text | AC12, AC14, AC15, AC16 | – | `src/factory/human.py`, `src/factory/review.py`, `src/factory/store/human.py`, `src/factory/store/migrations/005_submit_keys.sql`, `tests/test_human_api.py`, `tests/test_review.py` |
| T-002-02 | service: features, timeline, state, pause | AC17, AC18, AC20 | 01 | `src/factory/human.py`, `src/factory/models.py`, `src/factory/hooks.py`, `src/factory/cost/__init__.py`, `src/factory/queue/sqlite.py`, `src/factory/store/{db,human,runs,queue}.py`, `tests/test_features.py`, `tests/cost/test_today.py` |
| T-002-03 | a paused worker waits | AC19 | – | `src/factory/queue/worker.py`, `src/factory/queue/cli.py`, `deploy/factory-worker.service`, `docs/OPERATIONS.md`, `tests/queue/test_worker.py` |
| T-002-04 | password, sessions, login block, `factory web set-password` | AC1, AC3, AC4, AC6, AC7 | – | `src/factory/cli.py`, `src/factory/web/{__init__,cli,auth}.py`, `src/factory/store/web.py`, `src/factory/store/migrations/050_web.sql`, `tests/web/{__init__,test_auth,test_set_password}.py` |
| T-002-05 | app, guard, errors, login endpoints, `factory web` | AC1, AC2, AC4–AC10, AC21, AC22 | 04 | `src/factory/web/{app,guard,errors,cli}.py`, `tests/web/{conftest,test_guard,test_login,test_serve}.py` |
| T-002-06 | all other endpoints, docs | AC11–AC21, AC23 | 02, 03, 05 | `src/factory/web/{api,app,errors}.py`, `docs/{ARCHITECTURE,OPERATIONS}.md`, `README.md`, `tests/web/test_api.py` |

01, 03 and 04 can run at the same time. No task is `[trivial]`.

## T-002-01: what the service must tell apart

**Error kinds** (subclasses of `HumanError`, so the CLI does not change):

| Class | When | HTTP |
|---|---|---|
| `NotFound` | no such request, project or feature | 404 |
| `AlreadyClosed` (carries the closed `HumanRequest`) | somebody decided first | 409 |
| `KeyConflict` | submit key used for another project or text | 409 |
| `RepoUnreadable` | `_top_in_repo` cannot read git (the message has a path) | 500 |
| `HumanError` itself | bad input | 422 |

- `_project(name)` replaces every `self.cfg.project(...)` in `human.py` and turns `ConfigError` into `NotFound` with
  the same text.
- `answer`, `approve` and `dismiss` check "already closed" **first**, before the text, cause and budget checks.
  Otherwise the loser of a race gets 422 instead of 409 (AC16). The check inside the transaction stays; it reads the
  row again so that `AlreadyClosed` says how the request was closed.

**Submit key.** `submit_keys(key PRIMARY KEY, project, feature_id, created_at)`. New
`submit_once(project, request, *, key, by) -> str` returns the `FEAT-…` id; `submit` keeps its signature, and both
use one private `_create` inside the transaction.
- Order: empty text, unknown project, key lookup, git, then in **one** `db.tx()`: key lookup again, `_create`,
  insert the key. The first lookup makes a repeat work even when git fails.
- The text is compared, stripped, with `features.request`. No hash is needed.

**Spec text.** `details(ref, *, with_files=False)`; the CLI output stays as it is. With `with_files`, an
`approve_spec` request also gets `review: {files: [{path, text, reason}], error}`; others get `review: null`.
Call `git.changed_files` once for both `to_review` and `review`.
- Worktree gone → `files: []` and an `error`. `GitError` → the same; the git message goes to the log.
- `review.py`: `read_text(root, rel) -> (text | None, reason | None)`, reasons `outside`, `missing`,
  `not_a_file`, `not_text`, `too_large`.
  1. `os.path.realpath(root / rel, strict=True)` must be inside `realpath(root)` and a regular file. (Use
     `os.path.realpath`: on Python 3.12 `Path.resolve` raises `RuntimeError` for a symlink loop.)
  2. Open with `O_RDONLY | O_NONBLOCK | O_CLOEXEC`, then check **the descriptor** again: `fstat` is a regular file
     and `/proc/self/fd/N` is inside the root. An agent may swap the file for a link between 1 and 2.
  3. Read at most 1 MiB + 1 byte; decode strict UTF-8; a NUL byte means `not_text`.

Tests: symlink to a file outside, to a directory outside, through a linked parent directory, loop, FIFO, exactly
1 MiB and one byte more; two threads with the same key; the same key after reopening the store; two different
decisions at once give one job and one grant.

## T-002-02: reads for the UI

**One snapshot.** `Database.snapshot()`: a read transaction (`BEGIN` … `ROLLBACK`) under the same lock. `features`,
`feature` and `state` read everything inside it; without it a stage that moves on between two queries shows up as
`stopped`. `tx()` inside a snapshot must raise: joining it would silently lose the write. Never run git inside.

**Which features** (`HumanRepo.seen_features(project)`): `feature_of()` over the distinct subjects in `features`,
`events` and `runs`. A feature of which only a task was run by hand is listed too. Subjects that are neither
`FEAT-NNN` nor `T-NNN-NN` are skipped. Newest first = highest **number** (`FEAT-1000` before `FEAT-999`), because
features run by hand have no creation time. An unknown project or feature raises `NotFound`.

**State**: the first match of the AC17 table over the feature and its tasks. The gaps, settled:
- `stages` is a list of `{subject, role, request, cause}`. `waiting` lists **all** open requests, oldest first;
  `running` and `queued` list all such jobs, with `request` and `cause` null; `finished` and `stopped` list none.
- Only stored jobs count. A stage run with `factory run-stage` has no job, and the run row of a killed worker keeps
  the status `running` forever, so run rows never decide the state.
- `queued` includes jobs held for a merge and jobs in backoff or an outage. `dead`, `failed` and `cancelled` jobs
  do not count; a dead job has its request.
- `finished` needs the newest request, by `(created_at, id)`, of the feature **and its tasks**.
- New `SqliteQueue.live(project=None)`: queued and leased jobs, **without** the 1000-row limit of `jobs()`. It is
  not in the port; the service uses `getattr`, as `outage()` does.

**Timeline**: `RunRepo.feature_runs` uses the same `WHERE` as `feature_cost` (share the constant), so the costs add
up. `end` and `cost_usd` are null while `finished_at` is null. Model = `model_used` or `model`. Handoff status = the
**last** `handoff.accepted` event with that `run_id`, not the `handoffs` table: ctxkit does not fill it, and one run
can have a system handoff before its own. Run costs are not rounded; the feature cost is rounded as in `details`
(one helper for both). Requests: `HumanRepo.requests(state=None)` of the feature and its tasks.

**State of the factory** (`state()`): `{paused, outage, jobs: {queued, running}, running: [{project, subject, role,
job}], today}`. Do not call `SqliteQueue.status()`: it runs git.

**Today's money.** Core must not import cost, so cost registers a reader:
- `models.DaySpend(day, spent_usd, limit_usd | None)`; `HookRegistry.set_day_spend(fn)` and `day_spend()`, which
  returns `None` when nobody registered.
- `CostGovernor`: move the "levels plus grants" list out of `plan_run` into one method and use it in `today()` as
  well, picking `global_day`. Spending is returned also when the limit is off. Without the cost block, `today`
  is `{day: null, spent_usd: null, limit_usd: null}`.

**Pause**: `pause()` and `resume()` call the queue methods the CLI uses. No new events.

Tests: every row of the state table and each pair where two rows fit; a task request on a finished feature; day
change in a `cost.tz` other than UTC; a grant for today and for yesterday; limit off; no cost block.

## T-002-03: a paused worker waits

- `DurableWorker._loop`: remove the `paused()` exit. `lease()` already returns `None` while paused, so the existing
  branch gives the slot back, returns for `once`, and otherwise waits `poll_s` on `self.stop` (so SIGTERM works).
  `max_jobs` still ends the loop. Log a pause and its end once each, not at every poll.
- `SimpleWorker` already behaves this way.
- Change `test_pause_stops_worker_after_current_job` on purpose. Add: resume starts the second job in the same
  `work()` call; `--once` returns while paused; SIGTERM ends a paused worker.
- Texts: docstrings in `queue/cli.py`, the comment in `factory-worker.service`, "Pause and kill switch" in
  OPERATIONS. Say there that workers started before the update must be restarted once.

## T-002-04: password and sessions

`web/__init__.py`, `web/cli.py` and `web/auth.py` must import without FastAPI. `cli.py` mounts the group `web` always.

**Tables** (`050_web.sql`; range 050–059 for the new web block). Times are epoch seconds (REAL).
- `web_account(id = 1, password_hash, set_at, failures, blocked_until)`
- `web_sessions(token_hash PRIMARY KEY, created_at, expires_at)`

The database is the only state: nothing is cached in the process, so a new password works at once in a running server.

**Hash**: `scrypt$n$r$p$salt$hash`, with n=2^15, r=8, p=3, a 16-byte salt and `maxmem=64 MiB`. Verify with the stored
parameters and `hmac.compare_digest`. Normalize to NFKC before the length check and before hashing, in one shared
function: a terminal and a browser may encode "ệ" differently. Length 12 to 1024 characters.

**`Auth.login(password)`**, all under one process lock (one scrypt at a time):
1. Transaction: blocked → `Blocked(retry_after)`. Otherwise count the attempt as wrong **now**: `failures += 1`,
   and from the 5th on set `blocked_until = now + min(60 * 2^(failures - 5), 900)`.
2. Check the password, outside any transaction.
3. Right: a second transaction makes sure `password_hash` is still the one that was checked (else wrong password),
   resets `failures` and the block, deletes expired sessions and stores the new one.

Counting before the check gives AC7 without special cases: no more than 5 checks, one after a block expires, also with
two server processes or a crash in between. The 5th wrong password still gets 401; the next login gets 429.

**Sessions**: token `secrets.token_urlsafe(32)`, stored as SHA-256, valid for 7 days, not extended.

**`factory web set-password`**: `getpass` twice; a `GetPassWarning` (input would be visible) is an error; every refusal
exits 2. One transaction writes the hash, resets the block and deletes all sessions.

Tests: 20 threads with wrong passwords get 5 checks; the same with two `Database` objects on one file; one check after
expiry; the doubling and the 15-minute cap; password changed between steps 1 and 3; NFC and NFD input.

## T-002-05: app and protection

`create_app(svc, auth, *, host) -> ASGI app` = `Guard(FastAPI(...))`. The guard is a plain ASGI wrapper **outside**
FastAPI, not `add_middleware`: FastAPI's own 500 answers would otherwise miss the headers.

**Guard**, in this order:
1. `Host`: exactly one header, name in `127.0.0.1`, `localhost`, `[::1]` or the `--host` value; any port. An
   unspecified address (`0.0.0.0`, `::`) adds nothing. Else 400.
2. Every method except GET and HEAD: exactly one `Origin`, equal to `http://` + `Host`, compared in lower case with
   port 80 as default. Else 403. No OPTIONS exception.
3. Session, except for exactly `POST /api/login`. Else 401. The lookup touches SQLite, so run it in the threadpool:
   a busy database must not block the event loop.
4. Body (not for GET and HEAD): not `application/json` → 422; over 1 MiB → 413, counted while reading because
   `Content-Length` may be missing.

It adds `Cache-Control: no-store` and `X-Content-Type-Options: nosniff` to every answer, and closes websockets.

**FastAPI**: `docs_url`, `redoc_url` and `openapi_url` are `None`; `redirect_slashes=False`; request models are strict and
forbid extra fields; the JSON response uses `ensure_ascii=True` (stored agent text may hold lone surrogates).

**Errors**: always `{"error": {"code", "message", "data"}}`; `data` is null except for `already_closed`.

| Status | Codes |
|---|---|
| 400 / 403 / 413 | `bad_host` / `cross_site` / `too_large` |
| 401 | `no_session`, `wrong_password` |
| 404 | `not_found` (also for a wrong method) |
| 409 | `already_closed`, `key_conflict` |
| 422 | `invalid` |
| 429 | `login_blocked`, with `Retry-After` |
| 503 | `busy`: `sqlite3.OperationalError` whose `sqlite_errorcode & 0xff` is 5 or 6 |
| 500 | `internal`: fixed text; the exception goes to the log |

- **Trap**: FastAPI's default 422 answer repeats the input, so it would send the password back. Use only `loc` and
  `msg` of each error; for login a fixed message.
- FastAPI reports a body it cannot decode as 400: map it to 422. Register a handler for `Exception` too, or the
  answer is plain text.

**Endpoints**: `POST /api/login {password}` → 200 `{expires_at}` and the cookie `factory_session`; `GET /api/session`
→ 200 `{expires_at}`; `POST /api/logout` → 204, deletes this session and the cookie. The cookie has no `Secure`,
because there is no TLS.

**`factory web`**: the callback of the group (`invoke_without_command`). Checks in order, each exit 2: extra
installed, config, non-empty `--host`, sqlite queue, password set. A host that is not loopback prints a warning. Run
uvicorn with `proxy_headers=False` (otherwise `X-Forwarded-*` from a local program is trusted), `server_header=False`,
`ws="none"` and `log_config=None`.

Tests: `TestClient` with `base_url="http://127.0.0.1:8765"`. For every guard refusal, also check that the service was
not called. Log in with right and wrong passwords at DEBUG level, then search the log, events and answer bodies for
the password, the token and both hashes. Missing extra: `sys.modules["fastapi"] = None`. Patch `uvicorn.run`.

## T-002-06: endpoints and docs

All need a session. Handlers are plain `def` (threadpool), parse input and call one service method. `by="web"`.

| Endpoint | Service |
|---|---|
| `GET /api/projects` | `projects()` (new: configured names) |
| `POST /api/projects/{project}/features` `{key, request}` → 201 `{feature}`, also for a repeat | `submit_once` |
| `GET /api/projects/{project}/features` | `features` |
| `GET /api/projects/{project}/features/{feature}` | `feature` |
| `GET /api/requests?project=` | `inbox` |
| `GET /api/requests/{id}` | `details(with_files=True)` |
| `POST /api/requests/{id}/answer` `{text, add_budget?}` | `answer` |
| `POST /api/requests/{id}/approve`, `…/dismiss` `{note?}`, body optional | `approve`, `dismiss` |
| `GET /api/state` | `state` |
| `POST /api/pause`, `POST /api/resume` → `{paused}` | `pause`, `resume` |

- Decisions answer `{request, role, job}`; `role` and `job` are null after a dismiss.
- `already_closed` has `data: {state, answer, closed_by, closed_at}`.
- `key`: 1 to 200 characters. `NaN` and `Infinity` as budget are refused by the service (422).
- `projects()` is one line in `human.py`; add it in T-002-01 so that this task does not touch the service.

Docs: OPERATIONS "Web API" (install with `uv sync --extra web`, since a later plain `uv sync` removes it; password;
start; `ssh -L`; endpoints; the cookie risk below). ARCHITECTURE: §2 optional deps, §5 `day_spend`, §8 web block with
range 050–059, §9 "Web UI" without the API. README: one line in the command table.

Tests: one per endpoint against the CLI result; 404, 409 and 422 with their codes; one flow: submit, approve, pause.

## Risks

- **Cookies ignore the port.** Any other web server on the same host name that the owner's browser visits receives
  the session cookie, and could then use the API from outside the browser. The `Origin` check does not help here. The
  spec accepts running without TLS; OPERATIONS must say: open the factory as `127.0.0.1` and other local apps as
  `localhost`, and log out when done.
- **Agents run as the same user** as the web server and can read and write `factory.db`. The login protects against
  other web pages and other users, not against the factory's own agents. Say so in OPERATIONS.
- **Long write transactions** in the worker delay the web server by up to 10 s, then the answer is 503. The snapshot
  only reads and does not block the worker (WAL).
- **Old workers** keep the old pause behaviour until they are restarted.
- `human.py` is changed by 01 and 02: keep them in order.
