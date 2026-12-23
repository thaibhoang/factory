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
from pathlib import Path
from typing import IO, Any, Protocol

from factory.models import AgentRequest, AgentResult, RunStatus, Usage
from factory.ports import Kill, StreamCallback

log = logging.getLogger(__name__)

KILL_GRACE_S = 5.0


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


def build_argv(
    req: AgentRequest,
    *,
    binary: str = "claude",
    permission_mode: str = "dontAsk",
    extra_args: list[str] | None = None,
    system_prompt_file: Path | None = None,
) -> list[str]:
    argv = [
        binary,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        req.model,
        "--max-turns",
        str(req.max_turns),
    ]
    if req.effort:
        argv += ["--effort", req.effort]
    if req.max_cost_usd is not None:
        argv += ["--max-budget-usd", f"{req.max_cost_usd:g}"]
    if req.allowed_tools:
        argv += ["--allowedTools", ",".join(req.allowed_tools)]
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
    ) -> None:
        self.binary = binary
        self.permission_mode = permission_mode
        self.extra_args = list(extra_args or [])
        self.spawner: Spawner = spawner or PopenSpawner()
        self.kill_grace_s = kill_grace_s
        self.base_env = base_env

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
        )
        env = {**(self.base_env if self.base_env is not None else os.environ), **req.env}
        stderr_path = transcript.with_suffix(".stderr.log")
        try:
            handle = self.spawner.spawn(
                argv, cwd=req.cwd, env=env, stdin_text=req.prompt, stderr_path=stderr_path
            )
        except OSError as e:
            return AgentResult(status="error", final_text=f"spawn failed: {e}", transcript_path=transcript)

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
        return _result(status, kill_reason, exit_code, result_ev, transcript, stderr_path)

    def _stop(self, handle: ProcessHandle) -> int | None:
        handle.terminate()
        code = handle.wait(self.kill_grace_s)
        if code is None:
            handle.kill()
            code = handle.wait(self.kill_grace_s)
        return code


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
    if status is None:
        subtype = str(ev.get("subtype") or "")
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
    )


def _tail(path: Path, n: int = 2000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-n:]
    except OSError:
        return ""
