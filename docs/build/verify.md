# Group 1 — verify gate + anti-cheat (`factory.verify`)

Purpose: no LLM gate ever sees code that does not build, lint or pass its tests, and agents cannot make checks
pass by weakening them. Output to agents is short and actionable (failures only).

## Deliverables
1. **Stack profiles** `src/factory/profiles/{go,python,rails,ts}.yaml`: ordered steps, each
   `{name, cmd, scope: all|changed, timeout_s, required, parser}`; `format` command; test-file globs;
   skip-marker regexes; assertion regexes. Repo contract wins: if the repo has `make verify` /
   `make verify-changed BASE=<sha>` targets, use them instead of profile steps (profile still supplies globs).
   Go: `go build ./...`, `go vet ./...`, `golangci-lint run --new-from-rev=$BASE` (skip if missing, warn),
   `go test` on packages of changed files (`-count=1`, `-race` optional flag). Python: `ruff check`, `mypy` if
   configured, `pytest` on related tests. Rails: `rubocop` on changed, `bin/rails zeitwerk:check`, `rspec` on
   related specs. TS: `tsc --noEmit`, `eslint` changed, `vitest|jest --findRelatedTests`.
2. **Verify runner** (`verify/runner.py`): runs steps through the `Sandbox` port (network `none` by default),
   collects `ExecResult`s, and builds a `VerifyReport`: per step pass/fail/skip, duration, and a **trimmed
   failure digest** (parsers for `go test`/`go build`/`go vet`, pytest, ruff, rspec, tsc; generic fallback =
   last N lines). Digest budget default 1,200 tokens total; full logs saved to `state/verify/<run_id>/`.
3. **Anti-cheat** (`verify/anticheat.py`) on the diff base..working tree (incl. untracked):
   - edits to **protected paths** → blocker finding. Protected = globs in `.factory/protected.yaml` of the repo
     + files listed in the job payload `protected` (e.g. acceptance tests written by QA before dev).
   - new skip markers in test files (`t.Skip(`, `@pytest.mark.skip`, `xit(`, `it.skip(`, `skip:`, `pending`) →
     major.
   - net decrease of assertion count in a modified test file → major.
   - deleted test files → major. Changes to verify config (Makefile `verify` targets, CI files, lint configs,
     `.factory/**`) → major unless payload allows.
   Findings carry `source: anticheat`, `at: path:line`.
4. **Gate plugin** (`verify/__init__.py` `PLUGIN`): `after_agent` for roles `dev`, `qa` (configurable): run
   anti-cheat then verify; `GateOutcome(passed, findings, summary=digest)`; emit `verify.finished` with step
   stats. For `dev` the agent's own `verify.result` is ignored.
5. **Claude Code hooks** `hooks/claude/` (installed into a worktree by `factory verify install-hooks <worktree>`,
   merging into `.claude/settings.json` idempotently): PostToolUse(Edit|Write|MultiEdit) → run the profile's
   formatter on that file only (fail-open, ≤ 10 s); PreToolUse(Edit|Write|MultiEdit) → deny writes to protected
   paths with a one-line reason; PreToolUse(Bash) → deny `git commit --no-verify`, `git push`, edits via `sed -i`
   / redirection into protected paths. Small Python scripts, no deps beyond stdlib, each with tests.
6. CLI: `factory verify run <worktree> --base <ref> [--profile go]` prints the digest (exit 0/1);
   `factory verify install-hooks <worktree>`.

## Acceptance
- Fixture repos created in tests (tmp git repos) for Go and Python, run with the real local toolchains through
  `LocalSandbox` (skip when `go` is missing). Rails/TS profiles validated by parser unit tests on recorded
  outputs (no real toolchains needed).
- Broken build → `passed=False` with digest naming file:line; passing repo → `passed=True`; digest within budget.
- Each anti-cheat rule has a positive and negative test; a renamed (moved) test file is not "deleted".
- Hook scripts: deny/allow cases tested by feeding the JSON Claude Code sends on stdin.
- Integrates with core: an orchestrator test with FakeRunner where dev "edits" a protected test → synthetic
  `verify_failed` back to dev, gate_code not run.
