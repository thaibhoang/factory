# Group 4 — golden-task evals + learning loop (`factory.evals`, `factory.learning`)

Purpose: every change to prompts, models, contracts or blocks is measured on a fixed task set before it ships,
and recurring review findings turn into cheap deterministic checks.

## evals (`src/factory/evals/`, `golden/`)
1. **Golden task format** `golden/<suite>/<task>/`: `task.yaml` (`id`, `stack`, `start_role` dev|ba,
   `subject`, `spec` text or files, `budget_usd`, `max_visits_without_progress` (optional config override), `tags`), `repo/` (seed repo files, turned into a
   tmp git repo at run time), `hidden/` (acceptance tests copied in **after** the factory finishes — the agent
   never sees them), `expect.yaml` (`must_pass: [hidden test cmd]`, optional `must_not_change: [globs]`).
2. Suites: `golden/smoke/` — 3 tiny Go tasks (add a function with edge cases; fix a bug given a failing test;
   small HTTP handler + validation) and 1 Python task. Hidden tests real and meaningful.
3. **Harness** (`evals/harness.py`): for each task: materialize repo → build `Services` from a given config
   (runner `claude_code` for real runs, `fake` with a scripted solution for CI) → enqueue start stage → drive the
   worker until done/human/budget → copy `hidden/` → run `must_pass` via the Sandbox port → record `EvalResult`
   (pass, cost, tokens, rounds, wall time, escalations, loop kills, verify-fail count) in the store
   (`store/learning.py` tables `eval_runs`, `eval_results`, tagged with a `variant` label = config hash + git SHA
   + free label).
4. **Compare** (`evals/compare.py`): variant A vs B per task and overall: pass rate, cost, rounds; flags
   regressions (pass→fail, cost +20%); markdown + JSON output. CLI `factory evals run --suite smoke
   --variant NAME [--config …] [--fake]`, `factory evals compare A B`, `factory evals list`.
5. Real runs are `live`-marked and never run in `check.sh`. A `--fake` path with scripted FakeRunner solutions
   proves the harness end-to-end in CI (the scripted dev "writes" the solution files).

## learning (`src/factory/learning/`)
1. **Finding signatures** (`signatures.py`): normalize a finding (`sev`, rule-ish keywords, path pattern with
   IDs/numbers stripped, language) into a stable signature; deterministic, unit-tested.
2. **Miner** (`miner.py`, `on_event` + batch CLI): counts signatures across runs/projects over a window;
   threshold (default ≥ 3 occurrences in 14 days, ≥ 2 subjects) → a `Proposal`.
3. **Proposals** (`proposals.py`): kinds `conv_rule` (a line for the project's conventions doc / ctxkit
   `CONV`), `lint_rule` (suggested linter config or a small custom check script stub for the stack),
   `prompt_note` (a line for the role prompt). Written as files under `state/proposals/<id>.md` plus a DB row
   with status `new|accepted|rejected`; **never** auto-applied. CLI `factory learning mine`, `factory learning list`,
   `factory learning accept|reject <id>` (mounted under the plugin name; no `learn` alias, coordinator decision) (accept only marks + prints the patch to apply).

## Acceptance
- Golden format validated by a schema test; smoke suite tasks each have a scripted fake solution that passes
  hidden tests, and a deliberately wrong one that fails them.
- `factory evals run --suite smoke --fake` end-to-end green in tests (uses core orchestrator + MemoryQueue or
  SqliteQueue if available via provider name in config).
- Compare: regression detection table tests.
- Signatures: same issue phrased differently on different lines/IDs → same signature; different rule → different.
- Miner threshold/window tests with FakeClock; proposals idempotent (same signature → one open proposal).
