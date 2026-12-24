"""ClaudeCodeRunner: argv golden (acc. 6), transcript parsing (acc. 6), Kill/timeout (acc. 5)."""

from __future__ import annotations

import json
import stat
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from factory.models import AgentRequest
from factory.ports import CONTINUE, Kill, StreamAction
from factory.runners.claude_code import ClaudeCodeRunner, ProcessHandle, build_argv

FIXTURE = Path(__file__).parent / "fixtures" / "stream.jsonl"


def req(tmp_path: Path, **kw: Any) -> AgentRequest:
    base: dict[str, Any] = {
        "prompt": "do the task",
        "cwd": tmp_path,
        "model": "sonnet",
        "effort": "medium",
        "max_turns": 60,
        "timeout_s": 30,
        "max_cost_usd": 1.5,
        "allowed_tools": ("Read", "Edit", "Bash(go test *)"),
        "env": {"CTX_ROLE": "dev"},
        "transcript_path": tmp_path / "t" / "run.jsonl",
    }
    base.update(kw)
    return AgentRequest(**base)


def test_argv_golden(tmp_path: Path) -> None:
    argv = build_argv(
        req(tmp_path),
        binary="/usr/bin/claude",
        permission_mode="dontAsk",
        extra_args=["--strict-mcp-config"],
        system_prompt_file=Path("/s/sys.md"),
    )
    assert argv == [
        "/usr/bin/claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "sonnet",
        "--max-turns",
        "60",
        "--effort",
        "medium",
        "--max-budget-usd",
        "1.5",
        "--allowedTools",
        "Read,Edit,Bash(go test *)",
        "--append-system-prompt-file",
        "/s/sys.md",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--strict-mcp-config",
    ]
    lean = build_argv(
        req(tmp_path, allowed_tools=("Read", "Bash(go test *)", "Bash(git *)", "mcp__ctxkit")),
        restrict_tools=True,
        exclude_dynamic_prompt=True,
    )
    assert lean[lean.index("--allowedTools") + 1] == "Read,Bash(go test *),Bash(git *),mcp__ctxkit"
    assert lean[lean.index("--tools") + 1] == "Read,Bash"
    assert "--exclude-dynamic-system-prompt-sections" in lean
    minimal = build_argv(req(tmp_path, effort=None, max_cost_usd=None, allowed_tools=()))
    assert "--effort" not in minimal and "--max-budget-usd" not in minimal and "--allowedTools" not in minimal
    assert "do the task" not in minimal  # prompt goes on stdin


class FakeHandle:
    def __init__(self, lines: Iterable[str], block_after: bool = False) -> None:
        self._lines = list(lines)
        self.block_after = block_after
        self.signals: list[str] = []
        self.code: int | None = None

    @property
    def stdout(self) -> Iterator[str]:
        yield from self._lines
        while self.block_after and self.code is None:
            time.sleep(0.01)

    def terminate(self) -> None:
        self.signals.append("TERM")
        self.code = -15

    def kill(self) -> None:
        self.signals.append("KILL")
        self.code = -9

    def wait(self, timeout: float | None = None) -> int | None:
        if self.code is None and not self.block_after:
            self.code = 0
        return self.code


class FakeSpawner:
    def __init__(self, handle: FakeHandle) -> None:
        self.handle = handle
        self.calls: list[dict[str, Any]] = []

    def spawn(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], stdin_text: str, stderr_path: Path
    ) -> ProcessHandle:
        self.calls.append({"argv": argv, "cwd": cwd, "env": env, "stdin": stdin_text})
        return self.handle


def test_parses_recorded_transcript(tmp_path: Path) -> None:
    lines = FIXTURE.read_text().splitlines(keepends=True)
    sp = FakeSpawner(FakeHandle(lines))
    seen: list[str] = []

    def on_stream(e: dict[str, Any]) -> StreamAction:
        seen.append(e["type"])
        return CONTINUE

    r = ClaudeCodeRunner(spawner=sp, base_env={"PATH": "/bin"})
    res = r.run(req(tmp_path, system_append="be brief"), on_stream)
    assert res.status == "ok" and res.exit_code == 0
    assert res.session_id == "5f1c2a9e-1b7d-4c1e-9a55-0d2b8f3e7a11"
    assert res.usage.input_tokens == 2332 and res.usage.output_tokens == 163
    assert res.usage.cache_read_tokens == 15172 and res.usage.cache_write_tokens == 5550
    assert res.usage.cost_usd == 0.04127 and res.usage.num_turns == 3
    assert "```handoff" in res.final_text
    assert seen == ["system", "assistant", "user", "assistant", "user", "assistant", "result"]
    assert (tmp_path / "t" / "run.jsonl").read_text() == FIXTURE.read_text()
    call = sp.calls[0]
    assert call["stdin"] == "do the task" and call["env"] == {"PATH": "/bin", "CTX_ROLE": "dev"}
    assert "--append-system-prompt-file" in call["argv"]
    assert (tmp_path / "t" / "run.system.md").read_text() == "be brief"


def test_error_subtypes(tmp_path: Path) -> None:
    for subtype, want in (("error_max_turns", "error"), ("error_max_budget_usd", "budget")):
        line = json.dumps({"type": "result", "subtype": subtype, "is_error": True, "total_cost_usd": 2.0})
        res = ClaudeCodeRunner(spawner=FakeSpawner(FakeHandle([line + "\n"]))).run(req(tmp_path))
        assert res.status == want and res.usage.cost_usd == 2.0


def test_no_result_event_is_error(tmp_path: Path) -> None:
    res = ClaudeCodeRunner(spawner=FakeSpawner(FakeHandle(['{"type":"system"}\n']))).run(req(tmp_path))
    assert res.status == "error"


def test_kill_with_fake_spawner(tmp_path: Path) -> None:
    h = FakeHandle(['{"type":"system"}\n', '{"type":"assistant"}\n'], block_after=True)
    res = ClaudeCodeRunner(spawner=FakeSpawner(h), kill_grace_s=0.1).run(
        req(tmp_path), lambda e: Kill("loop") if e["type"] == "assistant" else CONTINUE
    )
    assert res.status == "killed" and res.kill_reason == "loop" and h.signals == ["TERM"]


def _script(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "fake-claude"
    p.write_text(f"#!{sys.executable}\n{body}")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


FOREVER = """
import json, sys, time, signal
if len(sys.argv) > 1 and "IGNORE_TERM" in sys.stdin.read():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
i = 0
while True:
    print(json.dumps({"type": "assistant", "i": i}), flush=True)
    i += 1
    time.sleep(0.01)
"""


def test_kill_real_process(tmp_path: Path) -> None:
    binary = _script(tmp_path, FOREVER)
    n = {"events": 0}

    def on_stream(e: dict[str, Any]) -> StreamAction:
        n["events"] += 1
        return Kill("too many turns") if n["events"] >= 5 else CONTINUE

    start = time.monotonic()
    res = ClaudeCodeRunner(binary=str(binary), kill_grace_s=2).run(req(tmp_path), on_stream)
    assert res.status == "killed" and res.kill_reason == "too many turns"
    assert res.exit_code is not None and res.exit_code < 0  # died by signal
    assert time.monotonic() - start < 5


def test_sigkill_after_grace_when_term_ignored(tmp_path: Path) -> None:
    binary = _script(tmp_path, FOREVER)
    res = ClaudeCodeRunner(binary=str(binary), kill_grace_s=0.3).run(
        req(tmp_path, prompt="IGNORE_TERM"), lambda e: Kill("stop")
    )
    assert res.status == "killed" and res.exit_code == -9


def test_wall_clock_timeout_real_process(tmp_path: Path) -> None:
    binary = _script(tmp_path, "import time\ntime.sleep(30)\n")
    start = time.monotonic()
    res = ClaudeCodeRunner(binary=str(binary), kill_grace_s=1).run(req(tmp_path, timeout_s=0.5))
    assert res.status == "timeout" and time.monotonic() - start < 4


def test_isolate_keeps_the_operators_connectors_out(tmp_path: Path) -> None:
    req = AgentRequest(
        prompt="p", cwd=tmp_path, model="sonnet", max_turns=1, timeout_s=1, allowed_tools=("Read",),
        transcript_path=tmp_path / "t.jsonl",
    )  # fmt: skip
    argv = build_argv(req, isolate=True)
    assert "--strict-mcp-config" in argv and argv[argv.index("--setting-sources") + 1] == "project,local"
    (tmp_path / ".mcp.json").write_text("{}")
    assert "--mcp-config" not in build_argv(req, isolate=True)  # this run may not use MCP tools anyway
    ctx = req.model_copy(update={"allowed_tools": ("Read", "mcp__ctxkit")})
    argv = build_argv(ctx, isolate=True)
    assert argv[argv.index("--mcp-config") + 1] == str(tmp_path / ".mcp.json")
    assert "--strict-mcp-config" not in build_argv(ctx)
