"""Shared helpers for the factory's Claude Code hooks (stdlib only).

Config: `<project>/.claude/factory-hooks.json`, written by `factory verify install-hooks`:
`{"protected": [globs], "format": "gofmt -w {file}", "format_globs": ["*.go"]}`.
Glob rules match `factory.verify.globs`: no `/` → basename; `**` → any directories.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

CONFIG = os.path.join(".claude", "factory-hooks.json")


def _compile(pattern: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        else:
            c = pattern[i]
            out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def match_any(path: str, patterns: list[str]) -> bool:
    for p in patterns:
        if "/" not in p.rstrip("/"):
            if _compile(p).match(path.rsplit("/", 1)[-1]):
                return True
        elif _compile(p.lstrip("/")).match(path):
            return True
    return False


def project_dir(event: dict[str, Any]) -> str:
    return os.environ.get("CLAUDE_PROJECT_DIR") or str(event.get("cwd") or os.getcwd())


def load_config(project: str) -> dict[str, Any]:
    try:
        with open(os.path.join(project, CONFIG), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def rel_path(path: str, project: str, cwd: str | None = None) -> str | None:
    """Path relative to the project, `/`-separated; None when it lies outside the project."""
    full = os.path.normpath(os.path.join(cwd or project, os.path.expanduser(path)))
    rel = os.path.relpath(full, os.path.normpath(project))
    if rel == ".." or rel.startswith(".." + os.sep):
        return None
    return rel.replace(os.sep, "/")


def _inside(full: str, d: str) -> bool:
    return full == d or full.startswith(d.rstrip(os.sep) + os.sep)


def denied_path(path: str, cwd: str | None, cfg: dict[str, Any], allow: str | None = None) -> str | None:
    """The deny path (factory state dir) `path` lies in, if any. `allow`: the agent's own worktree, which
    lives under the state dir (`<state_dir>/wt/...`) and stays writable."""
    full = os.path.realpath(os.path.join(cwd or os.getcwd(), os.path.expanduser(path)))
    if allow and _inside(full, os.path.realpath(allow)):
        return None
    for d in cfg.get("deny_paths") or []:
        d = os.path.realpath(str(d))
        if full == d or full.startswith(d.rstrip(os.sep) + os.sep):
            return d
    return None


def read_event() -> dict[str, Any]:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def deny(reason: str) -> None:
    """PreToolUse decision: deny with a one-line reason shown to the agent."""
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )
