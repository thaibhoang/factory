# Group 2 — cost governor + trace (`factory.cost`, `factory.trace`)

Purpose: spend is bounded at every level, loops are killed early, the right model is picked per stage, and
every dollar is attributable. Two plugins in one group (they share usage data).

## cost (`src/factory/cost/`)
1. **Pricing** (`pricing.py`): table in config (`cost.pricing.<model>: {input, output, cache_read, cache_write}`
   per MTok) with defaults in a YAML file; `cost_of(usage, model)`. Prefer the runner's `total_cost_usd` when
   present; store both (reported vs computed) to catch drift.
2. **Budgets** (`budget.py`): limits `per_run_usd`, `per_task_usd`, `per_feature_usd`, `per_project_day_usd`,
   `global_day_usd`; spent amounts read from the store (`store/cost.py`). `plan_run`: if a limit is already
   exceeded → `RunDenied(escalate=True)`; else cap `plan.max_cost_usd` to the remaining budget of the tightest
   level (passed to `claude --max-budget-usd`) and cap `max_turns` per role config. Warning event at 80%.
3. **Model routing policy** (`routing_policy.py`): pure function of (role, attempt, open findings with rounds,
   previous run status, task labels) → (model, effort). Defaults: role defaults from config; escalate gate_* to
   opus when any finding has `rounds ≥ 1`; escalate dev to opus/high after 2 failed verify rounds; downgrade qa
   to haiku for `labels.trivial`. Rules are data in config (ordered list of `{when: {...}, set: {...}}`), not code.
4. **Loop detector** (`loopdetect.py`), `on_stream` hook, stateful per run: kill when (a) the same tool call
   (name + normalized input hash) repeats ≥ N times (default 4), (b) the same failing test/build output
   signature repeats ≥ 3 times, (c) no Edit/Write for M consecutive turns after the first edit (default 15),
   (d) turn count passes the role cap. Emits `loop.detected` with the rule and evidence (short).
5. Plugin wires 2 + 3 into `plan_run`, 4 into `on_stream`, budget events into `on_event`.

## trace (`src/factory/trace/`)
1. `on_event` recorder → `store/trace.py` (events already stored by core; trace adds per-run usage rows,
   stage/round counters, and a `metrics` view layer). Transcript summary per run: tool-call counts by name,
   turns, bytes in/out of tool results (computed from the transcript file after the run).
2. Metrics (`metrics.py`, SQL in store): cost per feature / task / role / model / day; cost per AC (task acs);
   first-pass approval rate per gate; mean rounds per finding; escalation rate; verify-fail rate before gate;
   loop kills; cache-read ratio; tokens per run percentiles.
3. CLI: `factory report [--by role|model|feature|day] [--since] [--json]`, `factory trace run <run_id>`
   (timeline of events + tool-call summary), `factory trace export --since … > events.jsonl`.

## Acceptance
- Budget levels each tested (deny, cap, 80% warning) with FakeClock day boundaries (UTC + configurable tz).
- Routing rules tested as a table (≥ 10 cases), including precedence and config override.
- Loop detector: each rule positive/negative on synthetic stream events; integration test where FakeRunner
  streams a repeating tool call and the run ends `killed` with `loop.detected`.
- Cost computed vs reported mismatch > 5% → `cost.drift` event.
- `factory report --json` schema stable and covered by a snapshot test; metrics correct on a seeded DB.
- No metric query does a full scan per row in Python; SQL aggregates.
- The per-feature budget is the backstop for core review F5.1 (a pm that opens a follow-up task at every join
  never trips the no-progress cap): test that such a feature is denied and escalated once its budget is spent.
