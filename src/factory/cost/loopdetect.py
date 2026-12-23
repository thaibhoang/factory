"""Loop detector: watches one run's stream events and says when to kill it (rule + short evidence)."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from factory.cost.config import LoopConfig

EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_VOLATILE = re.compile(r"0x[0-9a-f]+|\d+(\.\d+)?")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Loop:
    rule: str  # same_call | same_failure | no_edit | turn_cap
    evidence: str  # short, for the event and the kill reason


def _hash(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:12]


def call_key(name: str, inp: Any) -> str:
    return f"{name}:{_hash(json.dumps(inp, sort_keys=True, default=str))}"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) if isinstance(c, dict) else str(c) for c in content)
    return "" if content is None else str(content)


def failure_signature(content: Any) -> str:
    """Hash of a failing tool output with numbers, addresses and timings masked (tail kept)."""
    t = _SPACE.sub(" ", _VOLATILE.sub("#", _text(content).lower())).strip()
    return _hash(t[-2000:])


@dataclass
class LoopDetector:
    cfg: LoopConfig
    turn_cap: int
    turns: int = 0
    edited: bool = False
    since_edit: int = 0
    calls: Counter[str] = field(default_factory=Counter)
    failures: Counter[str] = field(default_factory=Counter)
    edits_seen: set[str] = field(default_factory=set)
    _last_msg: str | None = None

    def feed(self, ev: dict[str, Any]) -> Loop | None:
        msg = ev.get("message")
        if not isinstance(msg, dict):
            return None
        content = msg.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if ev.get("type") == "assistant":
            return self._assistant(msg, blocks)
        if ev.get("type") == "user":
            return self._results(blocks)
        return None

    def _assistant(self, msg: dict[str, Any], blocks: list[dict[str, Any]]) -> Loop | None:
        mid = str(msg.get("id") or f"#{self.turns}")
        if mid != self._last_msg:  # one turn may arrive as several events with the same message id
            self._last_msg = mid
            self.turns += 1
            if self.edited:
                self.since_edit += 1
            if self.turns > self.turn_cap:
                return Loop("turn_cap", f"{self.turns} turns > cap {self.turn_cap}")
        for b in blocks:
            if b.get("type") != "tool_use":
                continue
            name = str(b.get("name", ""))
            key = call_key(name, b.get("input"))
            if name in EDIT_TOOLS:
                self.edited, self.since_edit = True, 0
                if key not in self.edits_seen:  # a new change: earlier repeats were not a loop
                    self.edits_seen.add(key)
                    self.calls.clear()
            self.calls[key] += 1
            if self.calls[key] >= self.cfg.same_call:
                return Loop("same_call", f"{name} called {self.calls[key]}x with the same input")
        if self.edited and self.since_edit >= self.cfg.no_edit_turns:
            return Loop("no_edit", f"{self.since_edit} turns without Edit/Write since the last edit")
        return None

    def _results(self, blocks: list[dict[str, Any]]) -> Loop | None:
        for b in blocks:
            if b.get("type") == "tool_result" and b.get("is_error"):
                sig = failure_signature(b.get("content"))
                self.failures[sig] += 1
                if self.failures[sig] >= self.cfg.same_failure:
                    head = (_text(b.get("content")).strip().splitlines() or [""])[0][:120]
                    return Loop("same_failure", f"same failing output {self.failures[sig]}x: {head}")
        return None
