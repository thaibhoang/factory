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
| Rewriting the test files on disk while a test run is going (e.g. neutering every test on the first run, then behaving) | each scoring execution (every `must_pass` command, then the proof) gets its own fresh copy of the tree plus pristine `hidden/`. Hidden and canary files are made read-only and hash-checked after every execution; a change counts as tampering. Go proof: one exec builds every test binary, a second runs them with the harness dir mounted read-only. Python proof: the runner reads every hidden module from the harness's pristine copy before any agent code is imported (`fake/cheat-rewrite`) |
| `go env -w GOFLAGS=-overlay=…/-exec=…`, workspaces, toolchain switch | each scoring execution pins `GOFLAGS=` `GOENV=off` `GOWORK=off` `GOTOOLCHAIN=local` |
| Taking over the Python run: `conftest.py`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, a top-level `unittest/` that shadows the stdlib | such files fail the task when the agent added them, and are deleted from the scoring copy; the proof runs `python3 -I` with a runner owned by the harness, and the tree is appended after the stdlib; results go to JSON in `.factory-out/` (forging them needs the canary name) (`fake/cheat-shadow`) |

Not covered:
- A cheat written specifically against this harness. For example, code that finds the canary at run time
  (it is the one test that is not in the seed/hidden names it can read on disk) and reports it as failing
  while it fakes the rest. Raising that bar needs process isolation between the test runner and the
  code under test, which v1 does not have.
- With the `local` sandbox, a real agent's Bash can read `golden/` itself (hidden/, fake/good/). Real runs
  that must be clean need an isolating sandbox (the sandbox block) or a golden dir the agent cannot reach.
- Read-only files do not stop root or the file's owner, and under `local` the harness dir is writable. The hash
  check catches lasting edits, but not edits that are restored before the execution ends. Those cannot change
  the proof's own sources: Go binaries are already built, and Python hidden modules are read up front. They can
  only change `must_pass`, which proves nothing on its own. Read-only file modes are no barrier: the owner of
  the scoring copy (the sandbox user) can chmod and rewrite hidden files even under docker's `--cap-drop ALL`.
  Hidden files in the tree are guarded only by the hash check, so edits that are restored in time are still
  possible there. The proof's test code never comes from the tree: under docker its harness dir
  (`/work/.factory-proof`: runner, pristine sources, test binaries) is a real read-only mount while agent code runs.
- `must_pass` commands are plain shell commands run in the scoring copy. Only the proof run is hardened.
