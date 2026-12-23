# factory

Self-hosted multi-agent software factory: role agents (`claude -p` processes) take a feature from spec to
merged, tested code — ba → gate_spec → pm → tech → gate_plan → dev (per task) → gate_code → qa → pm.
Deterministic checks run before any LLM gate; every decision is an event in SQLite.

Design and contracts: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Block specs: `docs/build/`.

## Install

```bash
uv sync --extra dev --python 3.12
uv run factory --help
```

Optional: ctxkit for context packs (`uv pip install -e /path/to/ctxkit`, then `context: {kind: ctxkit}`).

## Use

```bash
uv run factory init                  # writes factory.yaml from factory.example.yaml, creates ./state
$EDITOR factory.yaml                 # projects, roles, plugins
uv run factory doctor                # config, claude, git, state dir
uv run factory run-stage --project demo --role ba --subject FEAT-001   # one stage, synchronous
uv run factory worker                # lease/run loop on the configured queue (--once: one job)
```

Config path: `--config FILE` or `$FACTORY_CONFIG` (default `./factory.yaml`).

## Layout

- `src/factory/` — core: models, ports, hooks/plugins, config, orchestrator, runners, contexts, store.
- `src/factory/prompts/` — role prompts. `src/factory/store/migrations/` — SQL migrations (ranges per group).
- Blocks (`factory.verify`, `factory.cost`, …) plug in via `plugins:` in config.

## Check

```bash
scripts/check.sh                     # ruff + mypy + fast tests (must be green before handover)
uv run pytest -m docker              # needs Docker
uv run pytest -m live                # needs an authenticated claude CLI
```
