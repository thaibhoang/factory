"""Live smoke test against the real `claude` CLI (`pytest -m live`; needs auth, costs a few cents)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from factory.models import AgentRequest
from factory.runners.claude_code import ClaudeCodeRunner


@pytest.mark.live
def test_claude_round_trip(tmp_path: Path) -> None:
    if shutil.which("claude") is None:
        pytest.skip("claude not on PATH")
    req = AgentRequest(
        prompt="Reply with exactly the word PONG.",
        system_append="Answer tersely.",
        cwd=tmp_path,
        model="haiku",
        effort="low",
        max_turns=1,
        timeout_s=120,
        max_cost_usd=0.2,
        allowed_tools=("Read",),
        transcript_path=tmp_path / "t.jsonl",
    )
    res = ClaudeCodeRunner().run(req)
    assert res.status == "ok", (res.final_text, (tmp_path / "t.stderr.log").read_text())
    assert "PONG" in res.final_text and res.usage.output_tokens > 0 and res.session_id
