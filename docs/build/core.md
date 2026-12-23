# Group 0 — core

Builds the skeleton every other block plugs into. Must land before the four block groups start, so keep it
lean: interfaces stable, implementations minimal but correct.

## Deliverables
- `pyproject.toml` (uv, `factory` console script → `factory.cli:app`), `uv.lock`, `scripts/check.sh`,
  ruff/mypy/pytest config (markers `live`, `docker`), `.gitignore` (`state/`, `.venv/`), `README.md` (≤ 60 lines:
  what, install, `factory --help`, check).
- `models.py`, `events.py` (kind constants), `ids.py`, `ports.py`, `hooks.py`, `plugins.py`, `config.py` +
  `defaults.yaml` (role defaults: ba/tech opus high; pm, gate_* sonnet medium; dev sonnet medium; qa sonnet low;
  max_turns/timeouts sensible), `services.py`, `orchestrator.py`, `routing.py`, `handoff.py`.
- Implementations: `SystemClock`, `SubprocessProc`, `GitCli`, `ClaudeCodeRunner` (§4.1), `FakeRunner`,
  `NullContext`, `CtxkitContext`, `LocalSandbox`, `MemoryQueue`, `StoreEventSink`.
- `store/`: `db.py` (SQLite WAL, `busy_timeout`, migrations runner with a file lock, `schema_migrations`),
  `runs.py`, `events.py`, migrations `001_init.sql` (runs, events, handoffs, findings for NullContext).
- `prompts/<role>.md` — short role prompts (≤ 40 lines each) that state: scope of the role, read the pack /
  expand by ID, what to produce, and the exact handoff block format with the statuses allowed for that role.
- CLI (`typer`): `factory init` (writes `factory.yaml` from `factory.example.yaml`, creates state dir),
  `factory run-stage --project P --role R --subject S [--worktree W]` (one stage, synchronous, for debugging),
  `factory worker [--once]` (lease/run loop on the configured queue), `factory doctor` (config valid, `claude`
  on PATH, git, state dir writable; prints no secrets). Plugin CLIs mounted under their names.
- `factory.example.yaml` documenting every core key (block sections added later by their groups).
- `tests/fakes.py`: `FakeClock`, `FakeProc` (scripted by argv prefix), `FakeGit`, `FakeRunner` (scripted
  results + stream events), `RecordingSink`, `make_services(tmp_path, **overrides)`. `tests/conftest.py` fixtures.

## NullContext (native, no ctxkit)
Pack = role prompt-relevant files listed in the job payload (`payload.files`, cut to a token budget, est.
tokens = chars/4) + latest handoff for the subject + open findings; `push=True`. Handoffs/findings stored in the
DB (store/), finding replay per ARCHITECTURE §6 (open → claimed via `resolves` → closed by gate `closed` or
approval; reopened with `rounds += 1` otherwise). Validation: required keys, `to` matches the routing table,
≤ 5 `did` items, size ≤ 300 + 40·findings tokens.

## CtxkitContext
Lazy `import ctxkit`; `Project.open(worktree)`; `pack` → `proj.pack(role, subject)` with `push=False` when the
worktree has ctxkit hooks installed (`.claude/settings.json` contains `ctxkit hook session-start`), else `True`;
handoff/route/findings delegate to `proj.handoff/route/findings`. Env for the runner: `CTX_ROLE`, `CTX_SUBJECT`,
`CTX_BASE` (from payload). ctxkit 0.3 source for local testing: `/home/claude/ctxkit_src/ctxkit`
(`uv pip install -e` it into the venv; do **not** add it to `pyproject.toml` dependencies — add an optional extra
`ctx = []` comment pointing to it). Tests for it are skipped when `ctxkit` is not importable.

## Acceptance
1. `scripts/check.sh` green; `factory --help`, `factory doctor` work with the example config.
2. End-to-end test with `FakeRunner`: one feature goes ba → gate_spec → pm → tech → gate_plan → dev (fan-out to
   2 tasks) → gate_code (one `changes_requested` with a major finding, then approved after dev `resolves`) →
   qa → done, all through `MemoryQueue` + `factory worker --once` loop; events and runs persisted; final
   routing reaches pm with both tasks done.
3. A failing `after_agent` hook on a dev run produces the synthetic `verify_failed` handoff back to dev and
   never runs gate_code; a third consecutive failure on the same major finding escalates to `human`.
4. `plan_run` raising `RunDenied` stops the stage with `run.denied` + `escalated` events and no runner call.
5. `on_stream` returning `Kill` makes `ClaudeCodeRunner` terminate the process (tested with a fake spawner and
   with a real tiny Python script that prints JSON lines forever — marked normal, it is a local subprocess).
6. `ClaudeCodeRunner` builds the exact argv from an `AgentRequest` (golden test) and parses a recorded
   stream-json transcript fixture (write a realistic one: system init, assistant tool_use, user tool_result,
   result with usage + total_cost_usd).
7. Store: migrations idempotent, concurrent open safe (two processes), WAL on.
8. Missing/invalid handoff → one retry with the fix-up instruction, then `human`.
