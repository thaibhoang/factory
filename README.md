# factory

Self-hosted multi-agent software factory. Role agents (`claude -p` processes) take a feature from spec to
merged, tested code: ba → gate_spec → pm → tech → gate_plan → dev (one per task, in parallel worktrees) →
gate_code → qa → merge queue → pm. Code checks run before any LLM gate: build, tests, anti-cheat, budgets and
loop detection. Every decision is an event in SQLite.

Design and contracts: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Running it on a server:
[`docs/OPERATIONS.md`](docs/OPERATIONS.md). Block specs: `docs/build/`.

## Install

Needs Python ≥ 3.12, `uv`, `git`, an authenticated `claude` CLI and, for the docker sandbox, Docker.

```bash
uv sync --extra dev --python 3.12
uv run factory --help
```

Optional: ctxkit for context packs (`uv pip install -e /path/to/ctxkit`, then `context: {kind: ctxkit}`).

## Configure

```bash
uv run factory init        # writes ./factory.yaml from factory.example.yaml, creates ./state
$EDITOR factory.yaml       # projects, roles, plugins, block sections
uv run factory doctor      # config, claude, git + commit identity, state dir (prints no secrets)
uv run factory sandbox build-images && uv run factory sandbox doctor   # sandbox: docker (the default)
```

Config path: `--config FILE`, else `$FACTORY_CONFIG`, else `./factory.yaml`. The example ships the production
set: every block, the durable worker on the sqlite queue, the docker sandbox. Edit at least:

```yaml
projects:
  demo: {repo_path: /srv/repos/demo, base_branch: main, stack: go}   # stack = verify profile
sandbox: {kind: docker}            # local = no isolation (dev machines without Docker only)
```

Each block's section and its defaults are documented in `factory.example.yaml`. Unknown keys are errors.

## Run

```bash
uv run factory submit --help                    # start a feature from your own words
uv run factory inbox                            # what waits for you; then: show, approve, answer, dismiss
uv run factory queue status                     # pause flag, job counts
uv run factory run-stage --project demo --role ba --subject FEAT-001   # one stage, synchronous (debug)
uv run factory worker                           # lease/run loop (--once: one job)
uv run factory evals run --suite smoke --variant base --fake   # pre-flight check, no tokens (exit 1 = a failure)
```

A feature starts as a `ba` stage job; the worker takes it from there. On a server run the worker under
systemd: `deploy/factory-worker.service` (see `docs/OPERATIONS.md`).

## Commands per block

| Block | Commands |
|---|---|
| core | `init`, `doctor`, `worker`, `run-stage`, `report` (= `trace report`) |
| verify | `verify run WORKTREE --base REF` (gate by hand), `verify install-hooks`, `verify accept-protected` (humans only) |
| cost | no CLI: budgets, model routing and the loop detector run as hooks; spend shows in `factory report` |
| trace | `trace report [--by role\|model\|feature\|task\|day] [--since] [--json]`, `trace run RUN_ID`, `trace export` |
| sandbox | `sandbox build-images`, `sandbox doctor`, `sandbox reap` |
| queue | `queue pause` / `resume` (kill switch), `queue status`, `queue cancel JOB`, `queue reap`, `queue mark-merged PROJECT TASK` |
| web | `web` (browser UI and API with login), `web set-password` (see OPERATIONS "Web UI and API") |
| evals | `evals run --suite smoke --variant NAME [--fake] [--config VARIANT.yaml]`, `evals compare A B`, `evals list` |
| learning | `learning mine`, `learning note PROJECT SUBJECT "text"` (a lesson the factory missed), `learning list`, `learning accept ID` (prints the patch, applies nothing), `learning reject ID` |

Plugin commands appear only when the plugin is listed in `plugins:` of the loaded config.

## Layout

- `src/factory/` — core: models, ports, hooks/plugins, config, orchestrator, runners, contexts, store.
- `src/factory/{verify,cost,trace,sandbox,queue,evals,learning}/` — blocks; `src/factory/profiles/` — verify
  profiles per stack; `src/factory/prompts/` — role prompts; `src/factory/store/migrations/` — SQL.
- `docker/<stack>/Dockerfile` — sandbox images. `golden/` — eval suites. `deploy/` — systemd unit.
- `tests/` — per block; `tests/integration/` — every block together (real git + Go, scripted agents).

## Checks

```bash
scripts/check.sh           # ruff + mypy + fast tests (incl. tests/integration); green before every handover
uv run pytest -m docker    # docker sandbox + evals on docker (builds an offline Go image from the host's Go)
uv run pytest -m live      # needs an authenticated claude CLI (spends money)
```

`tests/integration/test_full_stack.py` runs a feature through all blocks with the sqlite queue, durable worker,
local sandbox and a real Go repo; it is the first place to look when blocks stop fitting together.
