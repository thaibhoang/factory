# Design note (v2, not implemented): running `claude -p` inside the sandbox

**Today (v1).** Agents run on the host in their worktree; only verification (`DockerSandbox`) is isolated.
The agent can read anything the factory user can, and reach any host.

**Goal.** Run each agent process in the same per-stack container as verification, so an agent can only
touch its worktree and can only talk to an allowlist of hosts.

**Shape.**
1. A `ContainerRunner` (runner provider `claude_container`) wraps `ClaudeCodeRunner`: same argv, same
   stream-json parsing and `Spawner` seam, but the spawned process is
   `docker run --rm -i --name factory-agent-<run_id> … factory-<stack>-agent claude -p …`. Prompt still on
   stdin; stdout lines still stream to `on_stream`, so the cost plugin's loop detector and kill path keep
   working (`Kill` → `docker kill`).
2. Image `factory-<stack>-agent` = `factory-<stack>` + the pinned `claude` CLI (no credentials baked in).
3. Mounts: worktree at `/work` (rw), the run's transcript dir (rw), a per-run read-only `CLAUDE_CONFIG_DIR`
   with settings/hooks; nothing else of the host. Same uid mapping, read-only root fs, tmpfs `/tmp`,
   `--cap-drop ALL`, pids/memory/cpu limits as `DockerSandbox`.
4. Credentials: the API key is passed through a file in a tmpfs secret mount (`--mount type=tmpfs` filled
   by `docker cp` before start, or Docker secrets), never as `-e` (visible in `docker inspect`) and never
   in argv. The env allowlist of `DockerSandbox` applies unchanged.
5. Egress: the container joins an internal network (`docker network create --internal factory-egress`)
   whose only route out is an HTTP CONNECT proxy container (e.g. a small Squid/tinyproxy config) with a
   host allowlist: `api.anthropic.com` plus per-project extras (`sandbox.egress_allow`, e.g. the Go module
   proxy for `go mod download`). `HTTPS_PROXY` points at it. Denied CONNECTs are logged and turned into
   `sandbox.egress_denied` events by a small log tailer. MCP servers the role needs (ctxkit) run inside the
   container (stdio) or are reached through the same proxy.
6. Verification inside the agent's run uses the same image, so "works for the agent" = "works for verify".

**Costs / risks.** Container start adds ~0.5–1 s per run (negligible against agent runtimes). Prompt
caching is unaffected (same CLI flags). Tool behaviour differs if the repo expects host tools not in the
image: the stack images become the contract. Proxy allowlists need care for package managers.

**Not doing in v1** (ARCHITECTURE §9): the egress proxy and the container runner.
