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
VOLATILE_INPUT = frozenset({"description", "timeout"})  # differ between identical calls
# Recognised test/build failure lines; each pattern's groups form the normalized failure.
FAILURE_PATTERNS = tuple(
    re.compile(p, re.M)
    for p in (
        r"^\s*--- FAIL: (\S+)",  # go test
        r"^FAIL\s+(\S+)",  # go package / jest suite
        r"^(?:FAILED|ERROR) (\S+::\S+)",  # pytest
        r"^test (\S+) \.\.\. FAILED",  # cargo test
        r"^\s*● (.+?)\s*$",  # jest / vitest test title
        r"^(\S+\.[A-Za-z]+):\d+:\d+: (.+)$",  # go build, gcc/clang, rustc-like file:line:col: message
        r"^(\S+\.tsx?)\(\d+,\d+\): (error TS\d+: .+)$",  # tsc
        r"^(error\[E\d+\]: .+)$",  # rustc
    )
)


@dataclass(frozen=True)
class Loop:
    rule: str  # same_call | same_failure | no_edit | turn_cap
    evidence: str  # short, for the event and the kill reason


def _hash(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:12]


def call_key(name: str, inp: Any) -> str:
    """Tool name + hash of the input minus volatile keys (Bash `description`, `timeout`), strings stripped."""
    if isinstance(inp, dict):
        inp = {k: v.strip() if isinstance(v, str) else v for k, v in inp.items() if k not in VOLATILE_INPUT}
    return f"{name}:{_hash(json.dumps(inp, sort_keys=True, default=str))}"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) if isinstance(c, dict) else str(c) for c in content)
    return "" if content is None else str(content)


def failure_lines(content: Any) -> list[str]:
    """The recognised test/build failures in a tool output (failing test names, compiler `file:line:col`
    errors), numbers masked, sorted. Empty for a generic error ("Exit code 1", "File does not exist.")."""
    text = _text(content)
    found = {
        _SPACE.sub(" ", _VOLATILE.sub("#", " ".join(g for g in m.groups() if g))).strip()
        for pat in FAILURE_PATTERNS
        for m in pat.finditer(text)
    }
    return sorted(found)


def failure_signature(content: Any) -> str | None:
    """Hash of `failure_lines`; None when nothing is recognised (such an error never counts)."""
    lines = failure_lines(content)
    return _hash("\n".join(lines)) if lines else None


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
        if ev.get("parent_tool_use_id"):  # a subagent's (Task) event: not a main-thread turn or call
            return None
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
                lines = failure_lines(b.get("content"))
                if not lines:
                    continue
                sig = _hash("\n".join(lines))
                self.failures[sig] += 1
                if self.failures[sig] >= self.cfg.same_failure:
                    head = lines[0][:120]
                    return Loop("same_failure", f"same failures {self.failures[sig]}x: {head}")
        return None
