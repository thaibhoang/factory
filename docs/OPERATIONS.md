# Operations (one Linux server)

## First deploy

1. A `factory` user with its own home (agents and checks must not read other users' files). Install `git`,
   `uv`, Docker (add `factory` to the `docker` group), and the `claude` CLI; log it in **as `factory`**
   (`sudo -iu factory claude` once, finish the login). `factory doctor` checks it is on PATH (not the login).
   Never run the worker as root: root-owned worktrees run as `nobody` in the sandbox and every check fails.
   The factory's own commits use `git: {author_name, author_email}` from the config (default
   `factory <factory@localhost>`); no `git config --global` is needed. `factory doctor` checks it.
2. `git clone … /srv/factory && cd /srv/factory && uv sync --python 3.12` (owned by `factory`).
3. `uv run factory init`, then edit `factory.yaml` (it already has every block, the durable worker, the
   sqlite queue and the docker sandbox): your `projects:` (repo clones owned by `factory`).
   Keep `state_dir` outside `/root`, `/etc`, `/run`: the docker sandbox refuses to mount from there.
4. `uv run factory sandbox build-images` (needs registry and GitHub access once), then
   `factory sandbox doctor`. Without the images every check exits 125. The image is the project's `stack`
   (`ts` → node, `rails` → ruby; `python-ts`: Python plus a TypeScript UI in `ui/`; `finamate`: the matefina monorepo, needs
   `verify: {repo_contract: false}`); marker files (`go.mod`, `package.json`, …) only when no stack is known.
5. `sudo cp deploy/factory-worker.service /etc/systemd/system/`, adjust `User`, `WorkingDirectory`,
   `FACTORY_CONFIG`, then `sudo systemctl enable --now factory-worker`. Logs: `journalctl -u factory-worker`.
6. Smoke test before real work, as `factory`: `uv run factory evals run --suite smoke --variant base --fake`
   (no tokens). Expect `PASS` ×4 and exit 0; exit 1 means a task failed (the run is still recorded).

Agents (dev, qa) run `Bash` on the host as `factory`; only the checks are sandboxed. They can read what
`factory` can read (`~/.claude`, `factory.db`, other projects' worktrees) and reach the network: never point
the factory at repos that hold production secrets; separate users or machines for unrelated projects.

## Budgets (cost block, on by default)

| Level | Default (USD) | What happens |
|---|---|---|
| `per_run_usd` | 10 | caps each run's `--max-budget-usd` |
| `per_task_usd` | off | – |
| `per_feature_usd` | 60 | feature + its tasks; further runs are denied and go to a human |
| `per_project_day_usd` | 150 | per project per day (`cost.tz`, default UTC) |
| `global_day_usd` | 300 | all projects per day |

A `budget.warning` event fires once per level and day at 80 %. Runs with less than `min_run_usd` (0.05) left
are denied (`escalated`, cause `denied`). Set a level to `null` to disable it. The loop detector kills runs that
repeat the same tool call (4×), the same failure (3×) or make no edit for 15 turns (`loop.detected`).

## Working with the factory (the inbox)

- `factory submit` starts a feature from your text; `factory inbox` lists what waits for you, `factory show ID`
  gives the details (ID = the last characters are enough).
- **A spec to approve** (`approve_spec`): `show` lists the files to read. `factory approve ID ["remark"]` starts
  planning; `factory answer ID "what to change"` sends it back to the BA, then you are asked again.
  No agent runs, and nothing is spent, while it waits. `approve_spec: false` on a project skips this stop.
- **A question or a stopped stage**: `factory answer ID "…"` resumes it (`--add-budget USD` when a budget ran
  out); `factory dismiss ID` closes it without running anything.
- Features started before `approve_spec` was on have no approval: `pm` asks for one the next time it runs.

## Finished features (native context only)

When `pm` says `done`, the pipeline stops and `factory inbox` shows a `feature_ready` request naming the branch
`ctx/<FEAT>`. The factory does not merge, push or check that you did. Either:

- review and merge the branch by hand, then `factory dismiss <request> [note]`. Dismiss is final: later `done`
  handoffs on that feature open no new request; or
- `factory answer <request> "<changes>"`: `pm` resumes with your text, plans the changes as new tasks and, once
  they are done, a new request opens.

Projects with `context: ctxkit` have no `done` and get no ready request.

## Web UI and API

`factory web` serves a browser UI (log in, inbox, decide, submit, follow features, pause and resume) and, under
`/api`, an HTTP API with a login. It needs the sqlite queue.

1. Install the extra: `uv sync --extra web`. A later plain `uv sync` removes it again.
2. Set the password (12 characters or more, asked twice): `factory web set-password`. Setting it again ends
   every session and lifts a login block, also while the server runs.
3. Build the UI (Node 24 or newer): `cd ui && npm ci && npm run build`. Build again after an update. The
   server reads `ui/dist` of the factory's own source checkout, whatever directory it is started from; an
   installation without the checkout has no UI.
4. Start: `factory web` (127.0.0.1:8765; `--host`, `--port`). There is no TLS: keep it on loopback and reach
   it from your machine with `ssh -L 8765:127.0.0.1:8765 you@server`.
5. Open `http://127.0.0.1:8765` in a browser and log in. Without a build that page says how to build; reload
   after building, no restart is needed.

In the UI, "Tính năng" lists a project's features; a feature's page shows its request, state and a timeline of
runs and requests. Above every view the factory state shows paused or not, an outage (reason and next try), the
running and queued jobs and today's spending, with "Tạm dừng" (as `factory queue pause`) and "Chạy tiếp"
(as `factory queue resume`). Both act on one press.

Only `/api` paths need the session; the files of the build are served without one. For the API, log in with `POST /api/login {"password": …}`; the answer sets the session cookie, valid for 7 days. After 5
wrong passwords login is blocked for 1 minute, doubling up to 15. Every request but GET needs an `Origin`
header equal to the address it is sent to (`http://127.0.0.1:8765`), and a body must be `application/json`.
Failures answer `{"error": {"code", "message", "data"}}`.

| Endpoint | Does |
|---|---|
| `POST /api/login`, `GET /api/session`, `POST /api/logout` | log in; when does the session end; log out |
| `GET /api/projects` | configured project names |
| `POST /api/projects/{project}/features` `{key, request}` | submit; the same `key` (1–200 characters) creates nothing new |
| `GET /api/projects/{project}/features` | features with cost and state |
| `GET /api/projects/{project}/features/{feature}` | one feature with its runs and requests |
| `GET /api/requests?project=` | the inbox |
| `GET /api/requests/{id}` | one request, with the text of a spec to approve |
| `POST /api/requests/{id}/answer` `{text, add_budget?}` | answer |
| `POST /api/requests/{id}/approve`, `…/dismiss` `{note?}` | approve a spec; dismiss |
| `GET /api/state` | paused, outage, jobs, today's spending and limit |
| `POST /api/pause`, `POST /api/resume` | as `factory queue pause` / `resume` |

Know the limits of the login:

- **Cookies ignore the port.** Any other web server on the same host name that your browser visits receives
  the session cookie and could then use the API from outside the browser. Open the factory as `127.0.0.1` and
  other local apps as `localhost`, and log out when done.
- **Agents run as the same user** as the web server and can read and write `factory.db`. The login protects
  against other web pages and other users, not against the factory's own agents.
- A worker in a long write transaction can delay an answer by 10 s; then it is 503: try again.

## Pause and kill switch

- `factory queue pause`: no new leases; workers finish their current job, then wait (the process stays).
  `factory queue resume`: they start queued jobs again by themselves. `factory worker --once` exits when
  the queue is paused. Workers started before this update still exit on pause and keep the old code until
  restarted: after updating, run `systemctl restart factory-worker` once.
- Stop: `systemctl stop factory-worker` sends SIGTERM and lets running agents finish, so a stop or restart can
  take up to `TimeoutStopSec` (65 min). Stop now: `systemctl kill --signal=SIGKILL factory-worker`; the jobs
  are re-leased after `lease_s`. Leftover sandbox containers: `factory sandbox reap`.
- One job: `factory queue cancel JOB_ID`. A failed merge (`merge.failed`): fix it in the feature worktree,
  then `factory queue mark-merged PROJECT TASK`.

## Outages: the factory waits by itself

When something outside the work is broken, the stage stops without a verdict on the agent's work, its job goes
back to the queue and no job starts until the time shown by `factory inbox` and `factory queue status`
(event `factory.paused`). Files the agent already changed stay in its worktree. A running worker goes on by
itself. Fixed it earlier? `factory queue resume`.

| kind | seen as | tries again | costs an attempt |
|---|---|---|---|
| `usage_limit` | Claude's usage or billing limit | 1 min after the reset; 15 min if unknown | no |
| `auth` | Claude is not logged in | every 5 min | no |
| `docker` | the daemon does not answer before a run | every 5 min | no |
| `docker` | the daemon dies, or an image is missing, during a check | every 5 min | yes |
| `api`, `claude` | API 5xx or overload; `claude` does not start | every 5 min | yes |

A job out of attempts (3) opens a request in the inbox, as any dead job.

## Where things live (`state_dir`, default `./state` next to the config)

`factory.db` (SQLite, WAL: jobs, runs, events, handoffs, cost, evals, learning) · `transcripts/<run>.jsonl`
(agent stream) · `wt/<project>/<FEAT>` (feature worktrees on `ctx/<FEAT>`, task worktrees beside them) ·
`verify/runs/<run>/` (full check logs, `change.patch`) · `verify/{cache,deps,pins}` · `evals/` ·
`proposals/` (learning). Back up `factory.db` with `sqlite3 factory.db ".backup …"`, not `cp`.

## Reading `factory report`

`factory report [--by role|model|feature|task|day] [--since 2026-01-31] [--json]`: one row per group with runs,
cost and tokens, then a TOTAL row and the metrics:

- `verify_fail_rate`, `first_pass_approval`, `mean_rounds_per_finding`: code quality of the agents.
- `escalation_rate`, `escalations_by_cause` (`needs_human`, `max_visits`, `rounds`, `denied`, `merge`, …):
  why work stops; `denied` usually means a budget, `max_visits` a loop between roles.
- `loop_kills`, `tokens_per_run`, `cache_read_ratio` (low → prompt cache misses), `cost_per_ac`.
- `totals.reported_usd` vs `computed_usd`: a gap means outdated `cost.pricing`.

Drill into one run with `factory trace run RUN_ID`; recurring findings become proposals with
`factory learning mine` / `list` (review, then `accept` prints the patch to apply by hand).
