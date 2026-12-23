#!/usr/bin/env python3
"""PreToolUse(Edit|Write|MultiEdit): deny writes to protected paths."""

from __future__ import annotations

import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import deny, denied_path, load_config, match_any, project_dir, read_event, rel_path  # noqa: E402


def decide(event: dict[str, Any], cfg: dict[str, Any], project: str) -> str | None:
    """Deny reason, or None to allow."""
    path = (event.get("tool_input") or {}).get("file_path") or ""
    if path and denied_path(str(path), event.get("cwd") or project, cfg, allow=project):
        return "the factory's state dir is off limits"
    rel = rel_path(str(path), project, event.get("cwd")) if path else None
    if rel is not None and match_any(rel, list(cfg.get("protected") or [])):
        return f"{rel} is protected (tests/config written by humans or QA); change the code instead"
    return None


def main() -> int:
    event = read_event()
    project = project_dir(event)
    reason = decide(event, load_config(project), project)
    if reason:
        deny(reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
