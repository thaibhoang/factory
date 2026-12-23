"""Transcript summary of one run: turns, tool calls by name, bytes of tool inputs and results."""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class Summary:
    turns: int = 0  # main-thread turns; tools and bytes include subagent (Task) calls
    tools: Counter[str] = field(default_factory=Counter)
    tool_input_bytes: int = 0
    tool_result_bytes: int = 0


def _size(v: Any) -> int:
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return len(s.encode("utf-8", "replace"))


def summarize(path: Path) -> Summary:
    """Read the JSONL transcript line by line; unparsable lines are skipped."""
    s = Summary()
    seen: set[str] = set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            msg = ev.get("message") if isinstance(ev, dict) else None
            if not isinstance(msg, dict):
                continue
            blocks = [b for b in msg.get("content") or [] if isinstance(b, dict)]
            if ev.get("type") == "assistant":
                mid = str(msg.get("id") or f"#{len(seen)}")
                if mid not in seen and not ev.get("parent_tool_use_id"):  # subagent turns are not turns
                    seen.add(mid)
                    s.turns += 1
                for b in blocks:
                    if b.get("type") == "tool_use":
                        s.tools[str(b.get("name", "?"))] += 1
                        s.tool_input_bytes += _size(b.get("input", {}))
            elif ev.get("type") == "user":
                for b in blocks:
                    if b.get("type") == "tool_result":
                        s.tool_result_bytes += _size(b.get("content", ""))
    return s
