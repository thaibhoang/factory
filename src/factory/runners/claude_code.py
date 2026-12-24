"""ClaudeCodeRunner: one `claude -p` process per AgentRequest (ARCHITECTURE §4.1).

The prompt goes on stdin (no argv length limit, not visible in `ps`). stdout is stream-json: one JSON object
per line, appended to the transcript and passed to `on_stream`. The final `{"type": "result"}` event carries
usage, cost, turns, result text and session id.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Protocol

from factory.models import AgentRequest, AgentResult, OutageInfo, RunStatus, Usage
from factory.ports import Kill, StreamCallback

log = logging.getLogger(__name__)

KILL_GRACE_S = 5.0
# `error` of an assistant message that stands for a failed API call
LIMIT_ERRORS = frozenset({"rate_limit", "billing_error"})
AUTH_ERRORS = frozenset({"authentication_failed", "oauth_org_not_allowed"})
API_ERRORS = frozenset({"server_error", "overloaded"})


class ProcessHandle(Protocol):
    @property
    def stdout(self) -> Iterable[str]: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int | None: ...  # None: still running after timeout


class Spawner(Protocol):
    def spawn(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], stdin_text: str, stderr_path: Path
    ) -> ProcessHandle: ...


class _PopenHandle:
    def __init__(self, p: subprocess.Popen[str], stderr_file: IO[str]) -> None:
        self._p = p
        self._stderr = stderr_file

    @property
    def stdout(self) -> Iterable[str]:
        assert self._p.stdout is not None
        return self._p.stdout

    def _signal(self, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._p.pid, sig)  # whole group: claude's tool subprocesses too

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)

    def wait(self, timeout: float | None = None) -> int | None:
        try:
            code = self._p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None
        self._stderr.close()
        return code


class PopenSpawner:
    def spawn(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], stdin_text: str, stderr_path: Path
    ) -> ProcessHandle:
        stderr_file = open(stderr_path, "w", encoding="utf-8")  # noqa: SIM115 - closed by the handle
        p = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )

        def feed() -> None:
            assert p.stdin is not None
            try:
                p.stdin.write(stdin_text)
                p.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        threading.Thread(target=feed, daemon=True).start()
        return _PopenHandle(p, stderr_file)


def builtin_tools(allowed: tuple[str, ...]) -> list[str]:
    """Built-in tool names behind `--allowedTools` entries (`Bash(go test *)` → `Bash`; MCP tools skipped)."""
    out: list[str] = []
    for t in allowed:
        name = t.split("(", 1)[0].strip()
        if name and not name.startswith("mcp__") and name not in out:
            out.append(name)
    return out


def build_argv(
    req: AgentRequest,
    *,
    binary: str = "claude",
    permission_mode: str = "dontAsk",
    extra_args: list[str] | None = None,
    system_prompt_file: Path | None = None,
    restrict_tools: bool = False,
    exclude_dynamic_prompt: bool = False,
    isolate: bool = False,
) -> list[str]:
    """`restrict_tools`: also pass `--tools` so only the allowed built-ins are *defined* (fewer prompt
    tokens). `exclude_dynamic_prompt`: per-worktree sections leave the system prompt (better cache reuse).
    `isolate`: none of the operator's own MCP servers, claude.ai connectors, plugins and skills. Connectors
    alone add ~150k tokens of tool definitions to every run, whatever `--tools` says."""
    argv = [binary, "-p", "--output-format", "stream-json", "--verbose"]
    argv += ["--model", req.model, "--max-turns", str(req.max_turns)]
    if req.effort:
        argv += ["--effort", req.effort]
    if req.max_cost_usd is not None:
        argv += ["--max-budget-usd", f"{req.max_cost_usd:g}"]
    if req.allowed_tools:
        argv += ["--allowedTools", ",".join(req.allowed_tools)]
        if restrict_tools:
            argv += ["--tools", ",".join(builtin_tools(req.allowed_tools))]
    if exclude_dynamic_prompt:
        argv += ["--exclude-dynamic-system-prompt-sections"]
    if isolate:
        argv += ["--strict-mcp-config", "--setting-sources", "project,local"]
        project_mcp = req.cwd / ".mcp.json"  # e.g. ctxkit; only when the run may use an MCP tool
        if project_mcp.is_file() and any(t.startswith("mcp__") for t in req.allowed_tools):
            argv += ["--mcp-config", str(project_mcp)]
    if system_prompt_file is not None:
        argv += ["--append-system-prompt-file", str(system_prompt_file)]
    argv += ["--permission-mode", permission_mode, "--no-session-persistence"]
    return argv + list(extra_args or [])


_EOF = object()


class ClaudeCodeRunner:
    def __init__(
        self,
        *,
        binary: str = "claude",
        permission_mode: str = "dontAsk",
        extra_args: list[str] | None = None,
        spawner: Spawner | None = None,
        kill_grace_s: float = KILL_GRACE_S,
        base_env: dict[str, str] | None = None,
        restrict_tools: bool = False,
        exclude_dynamic_prompt: bool = False,
        isolate: bool = False,
    ) -> None:
        self.binary = binary
        self.permission_mode = permission_mode
        self.extra_args = list(extra_args or [])
        self.spawner: Spawner = spawner or PopenSpawner()
        self.kill_grace_s = kill_grace_s
        self.base_env = base_env
        self.restrict_tools = restrict_tools
        self.exclude_dynamic_prompt = exclude_dynamic_prompt
        self.isolate = isolate

    def run(self, req: AgentRequest, on_stream: StreamCallback | None = None) -> AgentResult:
        transcript = req.transcript_path
        transcript.parent.mkdir(parents=True, exist_ok=True)
        sys_file = None
        if req.system_append:
            sys_file = transcript.with_suffix(".system.md")
            sys_file.write_text(req.system_append, encoding="utf-8")
        argv = build_argv(
            req,
            binary=self.binary,
            permission_mode=self.permission_mode,
            extra_args=self.extra_args,
            system_prompt_file=sys_file,
            restrict_tools=self.restrict_tools,
            exclude_dynamic_prompt=self.exclude_dynamic_prompt,
            isolate=self.isolate,
        )
        env = {**(self.base_env if self.base_env is not None else os.environ), **req.env}
        stderr_path = transcript.with_suffix(".stderr.log")
        try:
            handle = self.spawner.spawn(
                argv, cwd=req.cwd, env=env, stdin_text=req.prompt, stderr_path=stderr_path
            )
        except OSError as e:
            why = f"cannot start {self.binary}: {e}"
            return AgentResult(
                status="error",
                final_text=f"spawn failed: {e}",
                transcript_path=transcript,
                outage=OutageInfo(kind="claude", reason=why, counts=True),  # maybe only this cwd
            )

        lines: queue.Queue[object] = queue.Queue()

        def read() -> None:
            try:
                for line in handle.stdout:
                    lines.put(line)
            except (OSError, ValueError) as e:  # closed pipe after kill
                log.debug("stdout reader stopped: %s", e)
            finally:
                lines.put(_EOF)

        threading.Thread(target=read, daemon=True).start()

        deadline = time.monotonic() + req.timeout_s
        status: RunStatus | None = None
        kill_reason: str | None = None
        result_ev: dict[str, Any] | None = None
        facts = StreamFacts()
        with open(transcript, "a", encoding="utf-8") as tf:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status, kill_reason = "timeout", f"wall-clock timeout {req.timeout_s:g}s"
                    break
                try:
                    item = lines.get(timeout=min(remaining, 1.0))
                except queue.Empty:
                    continue
                if item is _EOF:
                    break
                line = str(item)
                tf.write(line if line.endswith("\n") else line + "\n")
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "result":
                    result_ev = ev
                else:
                    facts.observe(ev)
                if on_stream is not None:
                    action = on_stream(ev)
                    if isinstance(action, Kill):
                        status, kill_reason = "killed", action.reason
                        break
        if status is not None:
            exit_code = self._stop(handle)
        else:
            exit_code = handle.wait(self.kill_grace_s)
            if exit_code is None:  # stdout closed but the process lingers
                exit_code = self._stop(handle)
        res = _result(status, kill_reason, exit_code, result_ev, transcript, stderr_path)
        update: dict[str, Any] = {"model": facts.model}
        if res.status == "error" and result_ev is not None:
            update["outage"] = facts.outage(result_ev)
        if result_ev is None and facts.messages:
            update |= {"usage": facts.usage(), "usage_estimated": True}
        return res.model_copy(update=update)

    def _stop(self, handle: ProcessHandle) -> int | None:
        handle.terminate()
        code = handle.wait(self.kill_grace_s)
        if code is None:
            handle.kill()
            code = handle.wait(self.kill_grace_s)
        return code


class StreamFacts:
    """Model id (`system/init`), per-message usage (for runs that end without a `result` event) and what the
    stream says about usage limits and API errors."""

    def __init__(self) -> None:
        self.model: str | None = None
        self.messages: dict[str, dict[str, Any]] = {}
        self.limit_reset: datetime | None = None  # of the last rejected usage window
        self.limited = False
        self.error: str | None = None  # `error` of the last assistant message, e.g. authentication_failed

    def observe(self, ev: dict[str, Any]) -> None:
        if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("model"):
            self.model = str(ev["model"])
        elif ev.get("type") == "rate_limit_event":
            info = ev.get("rate_limit_info")
            if isinstance(info, dict):
                self.limited = info.get("status") == "rejected"
                self.limit_reset = _epoch(info.get("resetsAt")) if self.limited else None
        elif ev.get("type") == "assistant":
            self.error = str(ev["error"]) if ev.get("error") else None
            msg = ev.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                # one API message can span several events: keep its last usage only
                self.messages[str(msg.get("id") or f"#{len(self.messages)}")] = msg["usage"]
                if msg.get("model") and not self.model:
                    self.model = str(msg["model"])

    def outage(self, result: dict[str, Any]) -> OutageInfo | None:
        """Why a failed run is not the agent's fault, or None. Only structured fields decide: the text of a
        run is the agent's and proves nothing."""
        if not result.get("is_error"):
            return None
        code = result.get("api_error_status")
        reason = str(result.get("result") or self.error or f"API error {code}")[:300]
        if code == 429 or self.error in LIMIT_ERRORS:
            return OutageInfo(kind="usage_limit", reason=reason, until=self.limit_reset)
        if code == 401 or self.error in AUTH_ERRORS:
            return OutageInfo(kind="auth", reason=reason)
        if (isinstance(code, int) and code >= 500) or self.error in API_ERRORS:
            return OutageInfo(kind="api", reason=reason, counts=True)
        return None

    def usage(self) -> Usage:
        def total(key: str) -> int:
            return sum(int(u.get(key) or 0) for u in self.messages.values())

        return Usage(
            input_tokens=total("input_tokens"),
            output_tokens=total("output_tokens"),
            cache_read_tokens=total("cache_read_input_tokens"),
            cache_write_tokens=total("cache_creation_input_tokens"),
            num_turns=len(self.messages),
        )


def _epoch(v: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(v), UTC) if isinstance(v, int | float) else None
    except (OverflowError, ValueError, OSError):
        return None


def parse_usage(ev: dict[str, Any]) -> Usage:
    u = ev.get("usage") or {}
    return Usage(
        input_tokens=int(u.get("input_tokens") or 0),
        output_tokens=int(u.get("output_tokens") or 0),
        cache_read_tokens=int(u.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(u.get("cache_creation_input_tokens") or 0),
        cost_usd=float(ev.get("total_cost_usd") or 0.0),
        num_turns=int(ev.get("num_turns") or 0),
    )


def _result(
    status: RunStatus | None,
    kill_reason: str | None,
    exit_code: int | None,
    ev: dict[str, Any] | None,
    transcript: Path,
    stderr_path: Path,
) -> AgentResult:
    if ev is None:
        text = ""
        if status is None:
            status = "error"
            text = _tail(stderr_path)
        return AgentResult(
            status=status,
            exit_code=exit_code,
            final_text=text,
            transcript_path=transcript,
            kill_reason=kill_reason,
        )
    subtype = str(ev.get("subtype") or "")
    if status is None:
        if "budget" in subtype:
            status = "budget"
        elif subtype == "success" and not ev.get("is_error"):
            status = "ok"
        else:
            status = "error"
    return AgentResult(
        status=status,
        exit_code=exit_code,
        final_text=str(ev.get("result") or ""),
        usage=parse_usage(ev),
        session_id=ev.get("session_id"),
        transcript_path=transcript,
        kill_reason=kill_reason,
        subtype=subtype or None,
    )


def _tail(path: Path, n: int = 2000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-n:]
    except OSError:
        return ""
