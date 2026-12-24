# FEAT-002: Web API with login

## Context
Today a human works with the factory only through the CLI (`factory submit`, `inbox`, `show`, `answer`, …). This
feature adds an HTTP API with a login, so that a browser UI (a later feature) can do the same. The rules already
live in `HumanService` (`src/factory/human.py`); the API parses input and returns JSON, nothing more.

The API can start agents that spend money and run code on the host, so its login matters even on 127.0.0.1.

## Actors
- **Owner**: the one human account. Uses the API through a browser, and the CLI on the server.
- **Web server**: the new `factory web` process. Runs beside the worker, on the same database.
- **Other web pages** in the owner's browser, and other programs on the machine: not trusted.

## Fixed by the request
- FastAPI + uvicorn in `src/factory/web/`, in an optional extra `web`; started by `factory web`.
- 127.0.0.1 by default; no TLS, Tailscale or GitHub.
- One account; password set from the CLI, stored with `hashlib.scrypt`; session cookie.
- Business rules only in `HumanService`; missing reads are added there.

## Decisions to check when you approve this spec
Defaults chosen here. To change one, answer the approval request.
1. **Resume must really resume.** Today workers exit when the queue is paused and systemd leaves them stopped
   (`src/factory/queue/worker.py:100`, `docs/OPERATIONS.md` "Pause and kill switch"), so a resume from the browser
   would start nothing until someone logs in to the server. This feature makes a paused worker wait instead of
   exit (AC19). It is the only change to existing behaviour.
2. A session lasts 7 days from login and is not extended by use.
3. The password has at least 12 characters. After 5 wrong passwords in a row login is blocked for 1 minute, then
   after each further wrong one twice as long, up to 15 minutes. Open sessions keep working.
4. The default port is 8765.

## Acceptance criteria

### Starting the server
**FEAT-002.AC1: optional extra**
- Given an installation without the extra `web`
- When the human runs `factory web`
- Then it exits with code 2 and a message that says what to install
- And every other command, including the one that sets the password, works as before.

**FEAT-002.AC2: start**
- Given the extra is installed, a password is set and the queue is `sqlite`
- When the human runs `factory web`
- Then the API listens on 127.0.0.1:8765; `--host` and `--port` change that
- And a `--host` that is not a loopback address prints a warning that passwords travel unencrypted.
- And without a password, or with a memory queue, it exits with code 2 and says what to do.

### Password and session
**FEAT-002.AC3: set the password**
- Given the human is on the server
- When they run the password command
- Then it asks for the password twice without showing it and offers no argument or option that takes it
- And a password that is too short, or two that differ, is refused and changes nothing
- And only a scrypt hash with its own random salt and its parameters is stored
- And every session ends and any login block is lifted, also while the web server is running.

**FEAT-002.AC4: log in**
- Given a password is set
- When the owner logs in with it
- Then the answer sets a cookie with a new random token: `HttpOnly`, `SameSite=Strict`, `Path=/`, no `Domain`,
  expiring with the session
- And the database holds only a hash of the token
- And a wrong password gets 401 and no cookie.

**FEAT-002.AC5: am I logged in**
- Given a browser with or without a valid session
- When it asks for the session
- Then it gets 200 with the expiry time, or 401.

**FEAT-002.AC6: the session ends**
- Given a valid session
- When the owner logs out, 7 days pass, or a new password is set
- Then the same cookie gets 401 from then on, and logout also removes the cookie from the browser
- And logout leaves sessions in other browsers alone
- And a restart of the web server does not end a session.

**FEAT-002.AC7: wrong passwords are slowed down**
- Given 5 wrong passwords in a row
- When another login arrives during the block, even with the right password
- Then it gets 429 with `Retry-After`, and the password is not checked
- And logins sent at the same time cannot get more than 5 checks before the block
- And a restart of the web server does not lift the block; a successful login resets the count.

### Protection
**FEAT-002.AC8: everything else needs a session**
- Given no valid session
- When any path or method other than login is called, including unknown paths
- Then the answer is 401 and nothing is read or changed
- And FastAPI's own `/docs`, `/redoc` and `/openapi.json` are not served.

**FEAT-002.AC9: cross-site requests**
- Given a state-changing request (login and logout included), with or without a valid cookie
- When its `Origin` is missing or is not the scheme, host **and port** the request was sent to
- Then it gets 403 and nothing changes. A page on another port of `localhost` is refused too.
- And a body that is not `application/json` is refused; no GET changes anything; no CORS headers are sent.

**FEAT-002.AC10: Host header**
- Given a request whose `Host` name is not `127.0.0.1`, `localhost`, `[::1]` or the address given with `--host`
- When it arrives, on any path
- Then it gets 400 and nothing is read or changed
- And the port in `Host` is free, so an SSH tunnel on another local port works
- And `--host 0.0.0.0` or `::` does not allow every name.

### Submit and inbox
**FEAT-002.AC11: projects and submit**
- Given a session
- When the owner lists the projects, they get the names of the configured projects
- And when they submit a request text to one of them, the feature is created as with `factory submit` and the
  answer (201) has its `FEAT-…` id
- And an empty text gets 422 and an unknown project 404.

**FEAT-002.AC12: submit once**
- Given every submit carries a key made by the client, one per filled-in form
- When the same submit arrives again, also at the same time or after a restart
- Then no second feature or job is created and the answer has the first `FEAT-…` id
- And the same key with another project or text gets 409; a submit without a key gets 422.

**FEAT-002.AC13: inbox and one request**
- Given open requests
- When the owner reads the inbox (all, or one project), they get what `HumanService.inbox` returns, oldest first
- And when they open one request, they get everything `HumanService.details` returns; an unknown id gets 404.

**FEAT-002.AC14: read the spec**
- Given an `approve_spec` request
- When the owner opens it
- Then each file in `to_review` comes with its path relative to the worktree and its text
- And text is returned only for regular files whose real path, with links resolved, is inside the feature's
  worktree; the client cannot name a path
- And a file that is outside, deleted, not UTF-8 text or larger than 1 MiB is still listed, without text and
  with the reason
- And if the worktree is gone or git fails, the request still opens and says that the files cannot be shown.

**FEAT-002.AC15: answer, approve, dismiss**
- Given an open request
- When the owner answers it (text, optional extra budget), approves it (optional note) or dismisses it (optional
  note)
- Then the result is the same as with the CLI command, and the answer names the resumed role and job, if any
- And what the service refuses (no text where one is needed, a budget that is not positive, approving something
  that is not a spec) gets 4xx with the service's message and leaves the request open.

**FEAT-002.AC16: decide once**
- Given an open request
- When two decisions on it arrive, one after the other or at the same time, equal or different
- Then exactly one takes effect: at most one job and one budget grant
- And the other gets 409 with how the request was closed, so the UI can show it.

### Features and factory state
**FEAT-002.AC17: features of a project**
- Given a project in which features were submitted or run by hand
- When the owner lists its features
- Then each `FEAT-…` the factory has seen there is listed once, newest first, with its request text (if known),
  its cost including its tasks, its state, and the stages behind that state (subject and role)
- And the state is the first that fits, looking at the feature and its tasks:

| State | When |
|---|---|
| `waiting` | a request is open; its id and cause are included |
| `running` | a job is running |
| `queued` | a job is queued |
| `finished` | the newest request is a dismissed `feature_ready` |
| `stopped` | none of these: nothing goes on by itself |

**FEAT-002.AC18: timeline of a feature**
- Given a feature
- When the owner opens it
- Then they get the fields of AC17 and every run of the feature and its tasks, oldest first: subject, role, model,
  start, end, run status, handoff status, cost
- And a run that has not finished has no end and no cost yet
- And the costs of the runs add up to the feature's cost, which equals the one in the request details
- And its requests are included, open and closed, with cause, reason and answer: a stage refused before it ran
  (e.g. budget) shows up only there
- And an unknown feature gets 404.

**FEAT-002.AC19: pause and resume**
- Given a running worker
- When the owner pauses the queue, jobs already running finish and no new job starts; the worker process stays
- And when they resume, that worker starts queued jobs again without anyone touching the server. As with
  `factory queue resume`, this also ends the wait for a current outage.
- And pausing or resuming twice gives the same result as once, and both work the same from the CLI
- And `factory worker --once` still exits when the queue is paused, and SIGTERM still stops a paused worker.

**FEAT-002.AC20: state of the factory**
- Given a session
- When the owner reads the state
- Then they get: paused or not; the current outage (kind, reason, end) or none; the number of queued and of
  running jobs, with subject and role of the running ones; money spent today and the daily limit
- And "today", the spending and the limit are those the budget check uses for `global_day_usd`: time zone
  `cost.tz`, extra budget granted for the day included
- And the limit is `null` when it is switched off; without the cost block, both amounts are `null`.

### Errors, logs, documentation
**FEAT-002.AC21: errors**
- Given any request that fails, including input FastAPI rejects itself, unknown paths and unexpected errors
- When the answer is sent
- Then it is JSON of one shape, with a stable code and a message a human understands
- And the status fits: 401 no session, 403 cross-site, 404 not found, 409 already done, 413 body over 1 MiB,
  422 bad input, 429 blocked, 503 database busy, 500 anything else
- And a 500 shows no stack trace, path or SQL; the details go to the server log.

**FEAT-002.AC22: nothing secret leaks**
- Given logins, failed logins and normal use
- When logs, events and answers are read
- Then no password, session token or hash of either appears in them
- And answers carry `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

**FEAT-002.AC23: documentation**
- Given the change is merged
- When someone reads `docs/OPERATIONS.md` and `docs/ARCHITECTURE.md`
- Then they find: installing the extra, setting the password, starting the server, reaching it through an SSH
  tunnel, the list of endpoints, and the new pause behaviour; "Web UI" in ARCHITECTURE §9 is adjusted.

## Notes for the plan
- `HumanError` has one type for "not found", "already closed" and "bad input". The API needs to tell them apart
  without reading message texts (AC15, AC16, AC21); an unknown project is a `ConfigError`.
- `submit` has no protection against a repeat: each call allocates a new id (`src/factory/human.py:53`). The key
  of AC12 must be checked in the transaction that allocates the id.
- Cookies and `SameSite` ignore the port, so another local web app counts as same-site: hence the exact `Origin`
  check in AC9.
- The files in `to_review` are written by agents. A symlink in the worktree may point anywhere (AC14).
  `details()` lists absolute paths, and puts a git error into the same list as `(git: …)`.
- A login that checked the old password must not create a session after a new one was set (AC3).
- OpenSSL limits scrypt memory to 32 MiB unless `maxmem` is given. Run one password check at a time.
- `paused`, `pause` and `resume` are on `SqliteQueue`, not in the queue port, as `hold` is.
- Core does not import blocks, but the daily limit belongs to the cost block (AC20). Do not copy its rule.
- The feature cost is `RunRepo.feature_cost` (reported cost); budgets count `run_costs`. The two can differ, e.g.
  for killed runs. AC18 uses the first, AC20 the second.
- `tests/queue/test_worker.py:66` asserts that a pause ends the worker. AC19 changes that on purpose.
- New tables need a migration; ARCHITECTURE §8 has no range for a web block yet.
- Tests must run in the gate: FastAPI and its test client also belong in the `dev` extra.
- Suggested split: (1) service reads, error kinds, submit key; (2) worker pause; (3) password, sessions,
  protection, `factory web`; (4) endpoints and docs, after 1 and 3.

## Out of scope
- The React UI and serving static files; websockets or server-sent events.
- TLS, Tailscale, GitHub, reverse proxy support, a systemd unit for the web server.
- More accounts, roles, sign-up, password reset over HTTP, two-factor login, API tokens for scripts.
- Settings editor; plugins for the web layer.
- CLI actions not asked for: resume at another role (`answer --role`), priority, cancel job, mark-merged.
- Transcripts, check logs and diffs; merging a finished feature.
- Showing whether a worker process is alive.

## Open questions
None.
