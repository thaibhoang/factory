# Group 3 — sandbox + durable queue (`factory.sandbox`, `factory.queue`)

Purpose: runs survive crashes and restarts, parallel work never corrupts itself, and verification runs
isolated and reproducibly.

## sandbox (`src/factory/sandbox/`, `docker/`)
1. `DockerSandbox` provider `docker`: `docker run --rm` with the worktree bind-mounted at `/work`, image per
   stack (`docker/<stack>/Dockerfile`: go, python, ruby, node — slim, toolchain + linters), named cache volumes
   (`factory-gomod`, `factory-gocache`, `factory-pip`, `factory-bundle`, `factory-npm`), `--network none` by
   default (`network: default` allowed per spec), `--cpus`, `--memory`, `--pids-limit`, read-only root fs where
   the stack allows, non-root user mapped to the worktree owner, env allowlist (never pass host env wholesale;
   strip anything matching `*TOKEN*|*KEY*|*SECRET*|*PASSWORD*`). Timeout → `docker kill`. Commands built as
   argv lists only (no shell string interpolation of untrusted input).
2. `factory sandbox build-images [--stack go]`, `factory sandbox doctor` (docker reachable, images present).
3. Design note `docs/design/agent-in-container.md` (≤ 1 page): how v2 would run `claude -p` itself inside the
   container with an egress proxy allowlist. Not implemented.

## queue (`src/factory/queue/`, `store/queue.py`)
1. `SqliteQueue` provider `sqlite` implementing `JobQueue`: enqueue idempotent on `idempotency_key`; `lease`
   atomically (single `UPDATE … RETURNING` in `BEGIN IMMEDIATE`) by priority then `not_before` then id;
   lease expiry; `heartbeat(job_id)`; `fail(retry=True)` → exponential backoff with jitter from FakeClock-safe
   RNG seam, `max_attempts` → `dead`; `cancel`; expired leases are re-queued by `reap()` (crash recovery).
2. Limits: global max concurrent jobs, per-project, per-kind; global **pause/kill switch** (`factory queue
   pause|resume|status`, also stops the worker after current jobs).
3. `Worker` (replaces core's minimal loop via provider): N worker threads or processes (config), heartbeats while
   `run_stage` runs, graceful SIGTERM (finish or release lease), `factory worker` uses it. systemd unit in
   `deploy/factory-worker.service`.
4. **Worktree manager** (`queue/worktrees.py`): feature worktree `wt/FEAT-x` on `ctx/FEAT-x`, task worktrees
   from the feature branch (ARCHITECTURE/ctxkit protocol), cleanup of finished ones; all through the `Git` port.
5. **Fan-out planner** (`queue/fanout.py`): tasks with declared file globs (`payload.files` / ctxkit task
   `code:`) → batches where no two tasks in a batch overlap (glob/prefix overlap check); tasks without
   declarations run alone; respects dependency edges `payload.after`. Enqueues batch k+1 when batch k merged.
6. **Merge queue** (`queue/mergeq.py`): serial merge of approved task branches into the feature branch
   (`--no-ff`), then run verify (through the verify plugin's runner if loaded, else profile-less `make verify`)
   on the feature worktree; conflict or red → abort merge, event `merge.failed`, route `human`.

## Acceptance
- Queue: property-style tests (random enqueue/lease/fail/reap sequences, invariants: a job is leased by at most
  one owner, no job lost, attempts monotonic); two OS processes leasing concurrently from one DB never double
  lease (real subprocess test, small).
- Worker: crash simulation (kill mid-job) → job re-leased after lease expiry and completes once.
- Pause switch honoured; per-project limits honoured.
- Fan-out: overlap table tests; dependency ordering.
- Merge queue: real git tmp repos — clean merge, conflict abort, red verify abort.
- DockerSandbox: argv construction unit tests (env stripping, limits, network); real-docker tests marked
  `docker` (Docker is available in this workspace — run them) for a Go image: `go test` on a fixture repo, network
  blocked, timeout kill.
