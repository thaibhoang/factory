# Build / review protocol

Each block is built by one **builder** (kept across rounds) and reviewed each round by a **fresh reviewer**.
The coordinator relays between them. Max 10 rounds per block. Goal: best code for the fewest tokens.

Paths: repo worktree for group G = `/home/claude/wt/<G>` on branch `block/<G>` (core works in the main checkout
`/home/claude/thaibhoang/factory` on branch `block/core`). Review files: `/home/claude/factory-work/reviews/<G>/`.

## Builder
1. Read `docs/ARCHITECTURE.md`, your spec `docs/build/<G>.md`, this file. Read other code only as needed.
2. Build the smallest design that meets the spec's acceptance list. Tests next to the code (`tests/<block>/`).
   Run targeted tests while working; run `scripts/check.sh` once before handover — it must be green.
3. Commit (one or more commits per round) on your branch. Never commit to `main`.
4. Write `reviews/<G>/build-<n>.md` (≤ 40 lines): what changed, how to check it, known gaps, CORE-REQUESTs,
   and for rounds ≥ 2 the finding IDs fixed / disputed (with one-line reason).
5. Final reply to the coordinator: ≤ 80 words (round, commit SHA, check status, CORE-REQUEST yes/no).

## Reviewer (fresh each round)
1. Read `docs/ARCHITECTURE.md`, the spec, this file, then `reviews/<G>/build-<n>.md` and, for n ≥ 2, the
   previous `round-<n-1>.md`.
2. Review the diff `git diff <base>..block/<G>` (base given by the coordinator: `main` in round 1, the last
   reviewed SHA later — but judge the whole block when a fix needs context). Run `scripts/check.sh` yourself.
3. Look for, in order: spec/acceptance gaps; correctness bugs (write a failing test or exact repro when you
   can); contract violations of ARCHITECTURE (ports, ownership, SQL outside store, untestable I/O); security
   (shell injection, secrets in logs, path traversal); test quality (tests that cannot fail, missing edge
   cases); token/cost waste in the design; simplicity (dead code, over-abstraction). Style nits last.
4. Write `reviews/<G>/round-<n>.md`:
   ```
   verdict: APPROVE | CHANGES
   checked: <sha>  check.sh: green|red
   - F<n>.<k> [blocker|major|minor|nit] path:line — problem. Fix: hint.
   ```
   Severity: **blocker** = wrong behaviour on the main path, data loss, security hole, red check, spec item
   missing. **major** = bug on an edge path, contract violation, untested important branch. **minor** =
   clarity/robustness worth fixing. **nit** = optional.
   Re-check every open finding of the previous round: list it as `fixed`, `still open`, or `accepted dispute`.
5. Verdict APPROVE iff no open blocker/major. Do not edit code. Final reply: ≤ 60 words (verdict, counts).

## Coordinator
- Round n+1 starts only on CHANGES. Builder fixes blocker/major; minor if cheap; nits optional.
- After round 10 with open blocker/major: stop, record them in `reviews/<G>/OPEN.md` for the user.
- Merges `block/<G>` into `main` after APPROVE, runs `scripts/check.sh` on `main`.
