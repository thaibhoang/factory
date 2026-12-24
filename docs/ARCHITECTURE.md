# factory — Architecture (v1)

A self-hosted software factory: role agents (`claude -p` processes) take a feature from spec to merged,
tested code. Goals, in order: **correct code**, **few tokens/dollars**, **simple to run on one Linux server**.

This file is the contract between build groups. If code and this file disagree, fix one of them in the same
change and say so in the commit message.

## 1. Principles

1. **Deterministic first, LLM second.** Anything a program can check (build, lint, tests, diffs, budgets,
   loops) is checked by code before any LLM review. LLM gates only judge what code cannot.
2. **Never trust an agent's self-report.** The factory re-runs verification itself and reads usage from the
   runner, not from the agent's text.
3. **Small, explicit seams.** Core knows nothing about blocks. Blocks plug in through hook points and providers
   (§5). A block can be disabled by removing it from `plugins:` in config.
4. **Everything observable.** Every decision (deny, kill, escalate, route, retry) is an `Event` in the store.
5. **Testable without the world.** Unit tests never touch the network, real `claude`, real Docker or real
   subprocesses; I/O goes through ports (§4) with fakes in `tests/fakes.py`.
6. **No gold plating.** Build what the block spec asks; leave `TODO(vN):` notes for the rest.

## 2. Stack and conventions

- Python ≥ 3.12, `uv`, src layout `src/factory/`. Runtime deps: `typer`, `pydantic>=2`, `pyyaml`. Nothing else
  without a reason in the commit message. Optional extra
  `web` (only `factory web` needs it): `fastapi`, `uvicorn`. Dev deps: `pytest`, `pytest-timeout`, `ruff`,
  `mypy`, `types-PyYAML`, `httpx` and the extra `web`.
  Console script `factory = factory.cli:main` (mounts plugin CLIs, then runs the typer `app`).
- `scripts/check.sh` = `ruff check src tests` + `mypy src` + `pytest -q -m "not live and not docker"`.
  Must be green before every handover. Integration tests: `-m docker` (needs Docker), `-m live` (real `claude`).
- Ruff: line length 110, rules `E,F,W,I,B,UP,SIM,RUF`. mypy: `disallow_untyped_defs = true` for `src/`.
- **All SQL lives in `src/factory/store/`.** Other modules call repository methods.
- The store switches a new DB to WAL and applies migrations under one file lock at open (two first openers
  switching to WAL at once deadlock, and SQLite fails one with SQLITE_BUSY without calling the busy handler).
- Migrations: `src/factory/store/migrations/NNN_name.sql`, applied in order at open, recorded in
  `schema_migrations`. Never edit an applied migration; add the next number **in your group's range** (§8).
- Time comes from the `Clock` port; IDs from `factory.ids` (ULID-like, sortable). No `datetime.now()` in logic.
- Logging: stdlib `logging`, module loggers; no prints outside the CLI.
- Commits: `feat(core): …`, `fix(verify): …`, `test(queue): …`; English; no AI co-author trailers.
- Docs and identifiers in English.

## 3. Domain model (`factory/models.py`, core)

Roles: `ba, pm, tech, dev, gate_spec, gate_plan, gate_code, qa` and the pseudo-role `human`.
Subjects: feature `FEAT-012`, task `T-012-03` (same IDs as ctxkit).

| Model | Key fields |
|---|---|
| `ProjectRef` | `name`, `repo_path`, `base_branch`, `stack` (verify profile name) |
| `RunPlan` | `run_id`, `project`, `role`, `subject`, `worktree`, `model`, `effort`, `max_turns`, `timeout_s`, `max_cost_usd`, `allowed_tools`, `env`, `attempt`, `labels: dict` (job payload `labels` stringified, plus `job_id`) |
| `AgentRequest` | everything the runner needs: `prompt`, `system_append`, `cwd`, `model`, `effort`, `max_turns`, `timeout_s`, `max_cost_usd`, `allowed_tools`, `env`, `transcript_path`; plus `role`, `subject` (labels only, not passed to claude) |
| `Usage` | `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cost_usd`, `num_turns` |
| `AgentResult` | `status` (`ok`, `error`, `timeout`, `killed`, `budget`), `exit_code`, `final_text`, `usage`, `session_id`, `transcript_path`, `kill_reason`, `model` (real id from `system/init`), `usage_estimated` (no `result` event: tokens summed from assistant messages, `cost_usd=0` → price from tokens), `subtype` |
| `Finding` | `id` (`T-012-03.F4`), `subject`, `sev` (`blocker, major, minor, nit`), `ref`, `at`, `msg`, `state` (`open, claimed, closed`), `rounds`, `source` (`gate`, `qa`, `verify`, `anticheat`), `opened_by` (role) |
| `Handoff` | ctxkit schema: `subject, from_role, to_role, status, did, refs, changed, verify, findings, closed, resolves, open, next`, plus `id`, `created` |
| `ExecResult` | `cmd`, `exit_code`, `stdout`, `stderr`, `duration_s`, `timed_out` |
| `GateOutcome` | `passed: bool`, `findings: list[Finding]`, `summary: str` (≤ 300 tokens, already trimmed), `details_path` |
| `Event` | `id`, `ts`, `kind`, `project`, `subject?`, `role?`, `run_id?`, `job_id?`, `data: dict` |
| `Job` | `id`, `kind` (`stage`, …), `project`, `subject`, `role?`, `payload: dict`, `state` (`queued, leased, done, failed, dead, cancelled`), `attempts` (incremented by `lease`), `max_attempts`, `not_before`, `priority`, `idempotency_key`, `lease_owner?`, `lease_until?`, `last_error?` |
| `StageResult` | `run_id`, `handoff_id`, `next_role`, `status` (`routed, escalated, denied, verify_failed, waiting, done`), `enqueued: list[job id]` |

Pydantic v2 models, frozen where practical. Event kinds are strings with constants in `factory.events`
(`run.started`, `run.finished`, `run.denied`, `run.killed`, `verify.finished`, `handoff.accepted`,
`route.decided`, `escalated`, `job.*`, `budget.*`, `loop.detected`, …). Blocks add their own constants.

## 4. Ports (`factory/ports.py`, core) — Protocols, real impls in core or blocks, fakes in `tests/fakes.py`

```python
class Clock(Protocol):      def now(self) -> datetime: ...; def sleep(self, s: float) -> None: ...
class Proc(Protocol):       def run(self, argv: list[str], *, cwd: Path, env: dict[str, str] | None = None,
                                   timeout_s: float | None = None, stdin: str | None = None) -> ExecResult: ...
class Git(Protocol):        # worktree add/remove, diff (base vs working tree incl. untracked), changed_files,
                            # rev_parse, commit_all, merge_no_ff, current_branch — thin, Proc-based
class AgentRunner(Protocol):
    def run(self, req: AgentRequest, on_stream: Callable[[dict], StreamAction] | None = None) -> AgentResult: ...
class ContextProvider(Protocol):   # `project` scopes the store: subject IDs repeat across projects
    def pack(self, project, worktree, role, subject, payload: Mapping) -> Pack: ...
    def latest_handoff(self, project, worktree, subject) -> Handoff | None: ...  # agent may store it (ctxkit)
    def validate(self, project, worktree, h: Handoff) -> list[str]: ...
    def submit_handoff(self, project, worktree, h: Handoff) -> Handoff: ...  # id + stored finding ids; HandoffError
    def route(self, project, worktree, h: Handoff) -> str: ...               # next role or "human"
    def findings(self, project, worktree, subject) -> list[Finding]: ...
    def checks_passed(self, project, worktree, subject, role) -> None: ...   # close verify findings sent to role
    def tasks(self, project, worktree, feature) -> dict[str, str]: ...       # task -> todo|doing|review|qa|done|blocked
    def task_meta(self, project, worktree, task) -> dict: ...                # task card ({} unknown): acs, labels
class Sandbox(Protocol):
    def exec(self, spec: ExecSpec) -> ExecResult: ...   # ExecSpec: argv|shell, cwd(worktree), env, timeout_s,
                                                        # network: "none"|"default", image?, mounts?
class JobQueue(Protocol):
    def enqueue(self, job: Job) -> Job: ...             # idempotent on idempotency_key
    def lease(self, owner: str, kinds: list[str], lease_s: float) -> Job | None: ...
    def complete(self, job_id: str) -> None: ...
    def fail(self, job_id: str, error: str, *, retry: bool) -> None: ...
    def postpone(self, job_id: str, info: OutageInfo) -> datetime: ...  # outage: requeue, hold all leases
class EventSink(Protocol):  def emit(self, e: Event) -> None: ...
```

`StreamAction` = `Continue` | `Kill(reason)`. `Pack` = `text`, `tokens`, `hash`, `overflow`, `push` (bool: the
text must be put in the prompt; ctxkit's SessionStart hook pushes it itself → `push=False`), `env` (extra agent
env, e.g. `CTX_ROLE`), `notes` (always put in the prompt, even with `push=False`: factory feedback such as open
verify findings), `allowed_tools` (merged into the run's `--allowedTools`, e.g. `mcp__ctxkit`).
`Worker`: `work(orch, *, once, max_jobs) -> int` — the lease/run loop; it **owns `job.payload["worktree"]`**
(per-task worktrees, merge before the join) and calls `orch.run_stage(job)`. `Git` methods: `worktree_add(repo, path, branch, base)`, `worktree_remove(repo, path)`,
`diff(cwd, base)`, `changed_files(cwd, base)`, `rev_parse(cwd, ref)`, `commit_all(cwd, msg) -> sha | None`,
`merge_no_ff(cwd, branch, msg)` (raises `GitError` on conflict), `merge_abort(cwd)`, `worktree_attach(repo, path,
branch)` (existing branch, no `-b`), `current_branch(cwd)`. `FakeGit(conflicts={branch})` makes a merge fail.

Core implementations: `SystemClock`, `SubprocessProc`, `GitCli`, `ClaudeCodeRunner`, `FakeRunner` (scripted,
also used by golden tests), `NullContext` (native handoff/routing/findings, §6), `CtxkitContext` (lazy import
of `ctxkit`; tests skip when absent), `LocalSandbox` (Proc in the worktree, no isolation), `MemoryQueue`,
`StoreEventSink`.

### 4.1 `ClaudeCodeRunner`
`claude -p --output-format stream-json --verbose --model M --max-turns N [--effort E] [--max-budget-usd X]
[--allowedTools a,b] [--append-system-prompt-file F] --permission-mode P --no-session-persistence`
(+ `runner.extra_args`); the prompt goes on **stdin** (no argv size limit, not visible in `ps`). `P` =
`runner.permission_mode`, default `dontAsk` (`default` is not a valid choice in this CLI; `dontAsk` denies
anything outside `--allowedTools`). Token savers (on by default): `runner.restrict_tools` adds `--tools <built-in
names of allowed_tools>` so unused tool schemas are not sent; `runner.exclude_dynamic_prompt` adds
`--exclude-dynamic-system-prompt-sections` (cwd differs per worktree → shared cache). Flags verified against
`claude --help` (`/home/claude/factory-work/claude-help.txt`) and accepted by the real CLI (reached auth).
Reads stdout line by line (JSON per line), appends each line to
`transcript_path`, calls `on_stream(event)`; on `Kill` → SIGTERM, then SIGKILL after 5 s → `status=killed`.
Final `{"type":"result"}` event gives usage, `total_cost_usd`, `num_turns`, `result` text, `session_id`.
Wall-clock timeout → `status=timeout`. Unknown event fields are ignored. Process spawning goes through a small
`Spawner` seam so tests feed canned stream lines.

## 5. Plugins, hook points and providers (`factory/hooks.py`, `factory/plugins.py`, core)

A block is a package exposing `PLUGIN: Plugin`:

```python
@dataclass(frozen=True)
class Plugin:
    name: str                                     # "verify", "cost", "trace", "sandbox", "queue", "evals", "learning"
    register: Callable[[HookRegistry, Services, FactoryConfig], None] | None = None  # phase 2: hooks
    config_model: type[BaseModel] | None = None   # validates config section `<name>:`
    cli: typer.Typer | None = None                # mounted as `factory <name> …`
    provide: Callable[[HookRegistry, FactoryConfig], None] | None = None  # phase 1: providers
```

Plugin CLIs load the config with `factory.config.load_for_cli()`: it honours the global `factory --config`,
then `$FACTORY_CONFIG`, then `./factory.yaml`, and exits 2 with a message on errors. `factory report [ARGS]`
runs `factory trace report [ARGS]` when a plugin named `trace` with a CLI is loaded, with the plugin's exit code;
otherwise it exits 2 with a hint. `factory.cli._cfg()` still honours `cli._state["config"]` (deprecated seam). Core does not import trace.

A value a block offers to core has its own setter: `reg.set_day_spend(fn)` (cost) is read by
`reg.day_spend() -> DaySpend | None` (today's money in `HumanService.state`; `None` without the block).

Registration API: `reg.add_plan_run(fn)`, `reg.add_on_stream(fn)`, `reg.add_after_agent(fn)`,
`reg.add_on_event(fn)`, `reg.provide(kind, name, fn)` with `fn(cfg, deps: Deps) -> impl` (`Deps` = clock,
proc, git, store, events, hooks). `StageCtx` = `job, project, plan, worktree, services, cfg`.

Config `plugins: [factory.verify, factory.cost, …]` lists modules to load, in order. Hook points (ordered by
registration; exceptions in observers are logged and swallowed, in deciders they fail the stage closed):

| Hook | Signature | Semantics | Used by |
|---|---|---|---|
| `plan_run` | `(RunPlan, StageCtx) -> RunPlan` | chain; may change model/limits; raise `RunDenied(reason, escalate=True)` | cost |
| `on_stream` | `(RunPlan, dict) -> StreamAction` | first `Kill` wins | cost (loop detector) |
| `after_agent` | `(StageCtx, AgentResult, Handoff \| None) -> GateOutcome \| None` | all run; any `passed=False` → stage fails deterministic gate | verify |
| `on_event` | `(Event) -> None` | observers | trace, learning |

Providers: `registry.provide(kind, name, factory_fn)` for `sandbox`, `queue`, `context`, `runner`, `worker`;
config picks by name (`runner.kind`, `context.kind`, `worker.kind`, or the `kind` key of the plugin section
`sandbox:` / `queue:`). Core provides `simple` worker; `factory worker` runs `services.worker`. Core provides `local` sandbox, `memory` queue, `null`/`ctxkit` context,
`claude_code`/`fake` runner.

`Services` (frozen dataclass, built by `factory.services.build_services(cfg, **overrides)`): `clock, proc, git,
runner, context, sandbox, queue, events, store, hooks, worker`. Build order: core providers → every plugin's `provide`
→ providers resolved → `Services` → every plugin's `register`. Tests build it with fakes via
`tests/fakes.make_services()`. `store` = `factory.store.Store` (`.db` = `Database` with `tx()`/`query()`, core
repos `.runs`, `.events`, `.context`); blocks put their repos in their own `store/<block>.py` over `store.db`.

## 6. Stage pipeline (`factory/orchestrator.py`, core)

`run_stage(job) -> StageResult` for `job.kind == "stage"`:

1. Build `RunPlan` from config role defaults (`roles.<role>.model/effort/max_turns/timeout_s/allowed_tools`)
   and the job payload. Emit `run.planned`.
2. `hooks.plan_run` chain. `RunDenied` → event `run.denied`, route to `human`, stop.
3. `context.pack(...)`. `overflow` → escalate to `human` (event `escalated`).
4. Prompt = `prompts/<role>.md` + (pack text if `pack.push`) + `pack.notes` + job instructions + payload
   `check_notes` (summaries of the previous stage's *passing* `after_agent` outcomes, e.g. verify's
   `evidence: unproven`, ≤ 1200 chars, one hop only) + handoff instructions.
5. `runner.run(req, on_stream=hooks.on_stream)`. Persist run row + usage; emit `run.started/run.finished`.
6. Handoff: ask the context provider (ctxkit stores it when the agent calls `ctx_handoff`), else parse the last
   fenced ```` ```handoff ```` (or ```` ```ctx-handoff ````) YAML block of `final_text`. Missing/invalid →
   one fix-up run (role prompt + errors + tail of the previous reply, `max_turns ≤ 5`; `plan_run` runs again
   for it), then `human`. Only runs that replied are retried (`ok`, or `error_max_turns`); killed/timeout/
   budget/API errors go to `human`. A `plan_run` hook may change `plan.worktree`; from then on it is used for
   pack, agent, `after_agent` and the next job's payload.
7. `hooks.after_agent`. If any outcome failed and the role is an author role (`dev`, `qa`, `ba`, `pm`, `tech`):
   replace the agent's handoff by a **synthetic handoff** `from: system → to: <same role>`,
   `status: verify_failed`, findings = outcome findings (source `verify`/`anticheat`), so the LLM gate is
   never called on code that does not build/test. Counts as a round for escalation: verify findings need a
   **stable `id`** (else one is derived from `source|ref|msg`); a repeat of an open id gets `rounds += 1`. They
   are stored with `opened_by = "system:<role>"` and close only when a run of **that role** gets at least one
   `after_agent` outcome and all pass: the orchestrator calls `context.checks_passed(…, role)` (also when the
   agent stored its handoff itself). A run no check looked at (e.g. pm) closes nothing. Open verify findings
   always travel in `Pack.notes`, with every provider. System handoffs are stored natively even under
   ctxkit (not a ctxkit role); `Pack.notes` brings them back to the agent. Failed outcomes always emit
   `after_agent.failed`. An author handoff asking for help (`blocked`, `needs_human`, `open`) is kept; the
   synthetic handoff is submitted just before it, so the failing findings and their rounds are recorded. On a non-author run (gates) a failed outcome escalates to `human`.
8. `context.submit_handoff`, `context.route` → next role; `human` → event `escalated`. Otherwise enqueue the next
   `stage` job (idempotency key `"{subject}:{next_role}:{handoff_id}"`, payload carries `worktree`, `base`,
   `protected`, `allow_config`, `labels` (CARRY_PAYLOAD), `handoff_id` and `check_notes`. Labels are normalized
   to `{name: str}` (`[trivial]` → `{trivial: "true"}`, junk dropped); at fan-out a task card's `labels`
   are merged over the inherited ones for that task's dev job). Fan-out (gate_plan `approved` on a feature) enqueues one `dev` job per `todo`/`blocked`
   task (feature without tasks → dev on the feature); ordering/parallelism belongs to the queue block. Join: qa
   `done` on a task emits `task.done` (data `task`, `pending`, `acs` = number of the task's ACs from payload `acs`
   or the task card's `acs`, else null); when every task of the feature is done, one `pm` job on the feature is enqueued (key
   `"{feature}:pm:tasks-done:<hash of the task ids>"`, so a later task wave joins again). NullContext learns a feature's tasks from task IDs in pm/tech `refs`.
   A feature without tasks is built as one unit by the native context only; ctxkit's dev works on tasks, so
   there such a handoff is invalid (or, when the agent stored it itself, escalates: `needs_human`).
   **Spec approval** (`projects.<name>.approve_spec`, default true): when a feature's spec is finished
   (gate_spec `approved` / ba `spec_ready`), nothing is enqueued. `approval.requested` opens a human request
   (cause `approve_spec`) and the stage returns `waiting`; it is not an escalation. `approve` starts `pm`,
   `answer` sends the text back to `ba`, whose new spec needs a new approval. `pm` itself cannot pass a
   feature on while its newest approval request is not approved. A re-run of the same job asks only once.
9. Return `StageResult(run_id, handoff_id, next_role, status)`.

Finishing a feature (native context only): `pm` → `done` → `human`, offered and accepted only on a feature
whose tasks are all `done` (without tasks: qa accepted the feature) and with no `open` questions. When
`context.finishes(h)` is true (never under ctxkit, nor while a repeated finding is due, which escalates as
usual), step 8 is replaced: `handoff.accepted`, `route.decided` (`next_role: human`) and `feature.ready` (data
`cause: feature_ready`, `reason`, `handoff_id`, `branch`, `worktree`) are committed with the handoff and the
human request in **one transaction**, no job is enqueued and the status is `done`. It is not an escalation: no
`escalated` event, no escalation metrics, no loop cap reset. A re-run of a job that has a `feature.ready` event
returns at once. A feature has at most one `feature_ready` request open or dismissed (only an answer allows a
new one), and `job.dead` of the finishing job opens nothing. `feature.done` still means the join started.

`handoff.accepted` data carries `status`, `to`, `findings [{id, sev, ref, at, msg, source}]`, `closed`,
`resolves`, all with the **stored, qualified ids** (`submit_handoff` returns them; ctxkit's own numbering
included). The event log is the source of truth for trace/learning, also under ctxkit.

Escalation (native `NullContext` and ctxkit alike): a blocker/major finding with `rounds ≥ 2` → `human`.
NullContext replay = ctxkit's, plus: a gate re-listing a not-closed id adds a round (never resets) and keeps
the worst severity; a new finding never reuses an existing id; an approval closes the open findings its own
role opened (`opened_by`).

Loop cap (orchestrator, any context, one rule for every cycle; `factory/progress.py`):
`max_visits_without_progress` (default 4). Each subject has a monotonic high-water mark `(milestone,
done_tasks)`. Task milestones: dev `ready_for_review` < gate_code `approved` < qa `done`. Feature milestones:
spec approved (gate_spec `approved` / ba `spec_ready`) < tech `plan_ready` < plan approved (gate_plan `approved`
/ pm `ready_for_dev`) < the same three code milestones when a feature is built without tasks. `done_tasks` is the
number of distinct tasks of the feature that reached qa `done`. **Progress** means the mark strictly rises.
Re-reaching a milestone is not progress: a gate approving again inside a qa_failed lap does not count.
A role's `route.decided` stages on the subject are counted since the last progress; the stage that made the
progress does not count. An `escalated` or `approval.requested` event on the subject also resets the count (a human resume gets a fresh
budget), but it does not reset the mark. When the count is ≥ the cap, the stage escalates (`cause: max_visits`)
**before** running. After a verify escalation, resume at the author role: only a passing run of that role closes
its verify findings.

Every `escalated` event has `data.cause` ∈ `needs_human | max_visits | rounds | denied | overflow |
no_handoff | after_agent | submit | merge` (`merge`: the worker could not merge a task branch), plus a free-text `reason`. `feature.done` (data `tasks`) is emitted on the
feature when the pm join job starts (payload `join_tasks`; the durable worker runs it only after every task is
merged), once per join job.
Routing table = ctxkit `handoff_to` defaults (ba: spec_ready→pm, needs_review→gate_spec; pm: ready_for_plan→
tech, ready_for_dev→dev, needs_review→gate_plan; tech: plan_ready→pm, needs_review→gate_plan; dev:
ready_for_review→gate_code, blocked→pm; gate_spec: approved→pm, changes_requested→ba; gate_plan: approved→dev,
changes_requested→$reviewed.from; gate_code: approved→qa, changes_requested→dev; qa: done→pm, qa_failed→dev;
system: verify_failed→<same role>; any: needs_human→human).

Worker loop (`factory worker`, `factory.worker.run_next/work`; queue block replaces internals): lease →
`run_stage` → complete; a crashing stage → `fail(retry=True)` + `job.failed`.

## 7. Configuration (`factory/config.py`, core)

`factory.yaml` (path via `--config` or `FACTORY_CONFIG`):

```yaml
state_dir: ./state                # db, transcripts, logs
plugins: [factory.verify, factory.cost, factory.trace, factory.sandbox, factory.queue, factory.evals, factory.learning]
runner: {kind: claude_code, binary: claude, extra_args: [], permission_mode: dontAsk,
         restrict_tools: true, exclude_dynamic_prompt: true}  # fake: + script: F
context: {kind: "null", pack_budget_tokens: 6000}  # "null" | ctxkit (unquoted null is accepted too)
worker: {kind: simple}            # worker provider (queue block adds a durable one)
max_visits_without_progress: 4    # stages per (subject, role) without progress; the next goes to a human
projects:
  demo: {repo_path: /srv/repos/demo, base_branch: main, stack: go, approve_spec: true}
roles:
  dev: {model: sonnet, effort: medium, max_turns: 60, timeout_s: 3600,
        allowed_tools: [Read, Edit, Write, Bash, Grep, Glob]}
  # … one entry per role; defaults in factory/defaults.yaml
verify: {...}  cost: {...}  trace: {...}  sandbox: {...}  queue: {...}  evals: {...}  learning: {...}
```

Each plugin validates only its own section with its `config_model`. Unknown top-level keys → error.

## 8. Ownership (who may edit what)

| Group | Owns (create/modify freely) | Migration range | May touch outside (append only) |
|---|---|---|---|
| 0 core | everything not listed below; `tests/fakes.py`, `tests/conftest.py` | 001–009 | – |
| 1 verify | `src/factory/verify/**`, `src/factory/profiles/**`, `tests/verify/**`, `hooks/claude/**` | 010–019 | `tests/fakes.py` (add fakes), `factory.example.yaml` section |
| 2 cost+trace | `src/factory/cost/**`, `src/factory/trace/**`, `src/factory/store/cost.py`, `src/factory/store/trace.py`, `tests/cost/**`, `tests/trace/**` | 020–029 | same |
| 3 sandbox+queue | `src/factory/sandbox/**`, `src/factory/queue/**`, `src/factory/store/queue.py`, `docker/**`, `tests/sandbox/**`, `tests/queue/**`, `deploy/**` | 030–039 | same |
| 4 evals+learning | `src/factory/evals/**`, `src/factory/learning/**`, `src/factory/store/learning.py`, `golden/**`, `tests/evals/**`, `tests/learning/**` | 040–049 | same |
| 5 web | `src/factory/web/**`, `src/factory/store/web.py`, `tests/web/**` | 050–059 | same |

A group that needs a core change (new hook arg, new port method) does **not** edit core: it writes the request
in its handover notes ("CORE-REQUEST: …") and the coordinator applies it. Small additive fields on models are
the usual answer.

## 9. Out of scope for v1
Web UI in the browser (there is a web API, `factory web`; no frontend yet), multi-server, agent-in-container network egress proxy (design note only),
non-Claude engines (runner port allows them later), automatic edits to rules/prompts (learning only proposes).
