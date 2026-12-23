#!/usr/bin/env python3
"""PostToolUse(Edit|Write|MultiEdit): run the profile's formatter on the edited file only.
Fail-open: errors and timeouts (10 s) are ignored; the hook always exits 0 and prints nothing."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import load_config, match_any, project_dir, read_event, rel_path  # noqa: E402

TIMEOUT_S = 10


def command(event: dict[str, Any], cfg: dict[str, Any], project: str) -> str | None:
    """The formatter command for the edited file, or None."""
    fmt = cfg.get("format")
    path = (event.get("tool_input") or {}).get("file_path") or ""
    rel = rel_path(str(path), project, event.get("cwd")) if path else None
    if not fmt or rel is None or not match_any(rel, list(cfg.get("format_globs") or [])):
        return None
    if match_any(rel, list(cfg.get("protected") or [])):
        return None
    return str(fmt).replace("{file}", shlex.quote(rel))


def main(run: Callable[..., Any] = subprocess.run) -> int:
    event = read_event()
    project = project_dir(event)
    cmd = command(event, load_config(project), project)
    if cmd:
        try:
            run(cmd, shell=True, cwd=project, timeout=TIMEOUT_S, capture_output=True, check=False)
        except Exception:  # fail-open: formatting is a convenience
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
