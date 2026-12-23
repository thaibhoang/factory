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
# Directories at a token start, up to the last `/` before any `:`
# (`t/a/test_x.py::t[/api]` → `test_x.py::t[/api]`). Anchored at token starts: linear on long tokens.
_PATH = re.compile(r"(?<!\S)[^\s:]*/(?=\S)")
# A Bash command that changes files: an edit for same_failure once it succeeds
# (`2>&1`, `>/dev/null` excluded).
BASH_WRITE = re.compile(
    r"\bsed\b[^|;&]*\s-i|\bperl\b[^|;&]*\s-p?i|\btee\b|(?<![\d&>])>>?[ \t]*(?!&|/dev/null)[^\s&|;]"
    r"|\b(?:go (?:get|mod tidy)|npm (?:i|install)|pip install|uv add|git (?:apply|checkout|restore)|patch)\b"
)
_VOLATILE = re.compile(r"0x[0-9a-f]+|\d+(\.\d+)?")
_SPACE = re.compile(r"\s+")
VOLATILE_INPUT = frozenset({"description", "timeout"})  # differ between identical calls
# Recognised test/build failure lines: failing test names plus their failure message. Each pattern's groups
# form one normalized line. `[ \t]`, never `\s`, so no pattern crosses a newline.
FAILURE_PATTERNS = tuple(
    re.compile(p, re.M)
    for p in (
        r"^[ \t]*--- FAIL: (\S+)",  # go test name
        r"^[ \t]+\S+_test\.go:\d+: (.+)$",  # go test failure message (indented under --- FAIL)
        r"^[ \t]*(panic: .+)$",  # go panic
        r"^FAIL[ \t]+(\S+)",  # go package / jest suite
        r"^(?:FAILED|ERROR) (\S+::\S+)(?: - (.+))?$",  # pytest name - message
        r"^E[ \t]+(.+)$",  # pytest assertion detail
        r"^test (\S+) \.\.\. FAILED",  # cargo test
        r"^[ \t]*● (.+?)[ \t]*$",  # jest / vitest test title
        r"^(\S+\.[A-Za-z]+):\d+:\d+: (.+)$",  # go build, gcc/clang: file:line:col: message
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


def _norm(s: str) -> str:
    return _SPACE.sub(" ", _VOLATILE.sub("#", _PATH.sub("", s))).strip()


def failure_lines(content: Any) -> list[str]:
    """The recognised test/build failures in a tool output (failing test names and their messages, compiler
    errors) with directories, numbers and addresses masked, sorted. Empty for a generic error ("Exit code 1",
    "File does not exist."), which therefore never counts."""
    text = _text(content)
    matches = (m for pat in FAILURE_PATTERNS for m in pat.finditer(text))
    return sorted({_norm(" ".join(g for g in m.groups() if g)) for m in matches})


def failure_signature(lines: list[str]) -> str:
    return _hash("\n".join(lines))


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
    pending: dict[str, str] = field(default_factory=dict)  # tool_use id → "edit" | "write", until its result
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
        editing = False
        for b in blocks:
            if b.get("type") != "tool_use":
                continue
            name = str(b.get("name", ""))
            inp = b.get("input")
            key = call_key(name, inp)
            if name in EDIT_TOOLS:
                editing = True
                self._changed("edit", b.get("id"))
                if key not in self.edits_seen:  # a new change: earlier repeats were not a loop
                    self.edits_seen.add(key)
                    self.calls.clear()
            elif name == "Bash" and isinstance(inp, dict) and BASH_WRITE.search(str(inp.get("command", ""))):
                self._changed("write", b.get("id"))
            self.calls[key] += 1
            if self.calls[key] >= self.cfg.same_call:
                return Loop("same_call", f"{name} called {self.calls[key]}x with the same input")
        if not editing and self.edited and self.since_edit >= self.cfg.no_edit_turns:
            return Loop("no_edit", f"{self.since_edit} turns without Edit/Write since the last edit")
        return None

    def _changed(self, kind: str, tool_use_id: object) -> None:
        """A change attempt counts once its result succeeds (a failed Edit changed nothing)."""
        if tool_use_id:
            self.pending[str(tool_use_id)] = kind
        else:  # no id to match a result to: count it now
            self._apply(kind)

    def _apply(self, kind: str) -> None:
        self.failures.clear()  # same_failure means stuck: failing again after a change is work
        if kind == "edit":  # Bash writes reset only same_failure; no_edit keeps counting Edit/Write turns
            self.edited, self.since_edit = True, 0

    def _results(self, blocks: list[dict[str, Any]]) -> Loop | None:
        for b in blocks:
            if b.get("type") != "tool_result":
                continue
            kind = self.pending.pop(str(b.get("tool_use_id")), None)
            if kind is not None and not b.get("is_error"):
                self._apply(kind)
            if b.get("is_error"):
                lines = failure_lines(b.get("content"))
                if not lines:
                    continue
                sig = failure_signature(lines)
                self.failures[sig] += 1
                if self.failures[sig] >= self.cfg.same_failure:
                    head = lines[0][:120]
                    return Loop("same_failure", f"same failures {self.failures[sig]}x: {head}")
        return None
