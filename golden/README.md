# Golden tasks

Format: see `src/factory/evals/golden.py`. Each task contains `task.yaml`, `expect.yaml`, `repo/` (seed),
`hidden/` (acceptance tests) and `fake/<solution>/` (scripted solutions for `--fake`). Required solutions are
`good`, `bad` and `cheat`. Optional `cheat-*` solutions attack the scoring itself. Every solution except `good`
must fail. `tests/evals` checks this for every smoke task.

## Threat model of the scoring

The agent's code runs in the same process as the hidden tests, so scoring treats that code as hostile.
Scoring happens only after the factory has finished. It covers the following:

| Attack | Defence |
|---|---|
| Agent reads hidden tests in or near its worktree | `hidden/` is copied only into a throwaway scoring copy (system temp, no `.git`), which is deleted after scoring |
| Hard-coding or special-casing the obvious cases | hidden tests use tables and seeded property checks; `fake/cheat` must fail |
| Exit 0 without testing (`TestMain` + `os.Exit(0)`, `os._exit(0)` on import) | the harness reads the expected test names from `hidden/` and each must report a pass exactly once; Go `TestMain` outside `hidden/` fails the task |
| Blanket forgery of the reporter (e.g. Go `init()` printing test2json `PASS` for every `-test.run` name) or no-op'd test methods (`_callTestMethod` patch) | a random-named canary test, which always fails, is added to every scoring copy and must be reported failing; results for unknown tests or duplicate results count as tampering (`fake/cheat-forge`, `fake/cheat-noop`) |
| Taking over the Python run: `conftest.py`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, a top-level `unittest/` that shadows the stdlib | such files fail the task when the agent added them, and are deleted from the scoring copy; the proof runs `python3 -I` with a runner owned by the harness, and the tree is appended after the stdlib; results go to JSON outside the tree (`fake/cheat-shadow`) |

Not covered:
- A cheat written specifically against this harness. For example, code that finds the canary at run time
  (it is the one test that is not in the seed/hidden names it can read on disk) and reports it as failing
  while it fakes the rest. Raising that bar needs process isolation between the test runner and the
  code under test, which v1 does not have.
- With the `local` sandbox, a real agent's Bash can read `golden/` itself (hidden/, fake/good/). Real runs
  that must be clean need an isolating sandbox (the sandbox block) or a golden dir the agent cannot reach.
- `must_pass` commands are plain shell commands run in the scoring copy. Only the proof run is hardened.
