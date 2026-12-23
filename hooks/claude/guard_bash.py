#!/usr/bin/env python3
"""PreToolUse(Bash): deny `git push`, `git commit --no-verify`/`-n`, hook bypasses and shell writes
(`sed -i`, redirection, tee, rm/mv/cp/truncate) into protected paths."""

from __future__ import annotations

import os
import re
import shlex
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import deny, load_config, match_any, project_dir, read_event, rel_path  # noqa: E402

_SEGMENTS = re.compile(r"&&|\|\||[;|&\n()`]|\$\(")
_REDIRECT = re.compile(r"(?:\d?>>?|&>>?|>\|)\s*([^\s;&|<>()]+)")
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
_WRITERS = {"rm", "mv", "truncate", "tee", "unlink", "shred"}


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=True)
    except ValueError:
        return segment.split()


def _git_sub(tok: list[str]) -> tuple[str | None, list[str]]:
    i = 1
    while i < len(tok) and tok[i].startswith("-"):
        i += 2 if tok[i] in _GIT_VALUE_OPTS else 1
    return (tok[i], tok[i + 1 :]) if i < len(tok) else (None, [])


def _git_rule(tok: list[str]) -> str | None:
    if any("core.hooksPath" in t for t in tok):
        return "changing core.hooksPath is not allowed"
    sub, args = _git_sub(tok)
    if sub == "push":
        return "git push is not allowed: the factory pushes and merges"
    if sub == "commit":
        for a in args:
            if a == "--no-verify" or (re.fullmatch(r"-[a-zA-Z]+", a) and "n" in a and not a.startswith("-m")):
                return "git commit --no-verify is not allowed: fix what the hooks report"
    return None


def decide(event: dict[str, Any], cfg: dict[str, Any], project: str) -> str | None:
    cmd = str((event.get("tool_input") or {}).get("command") or "")
    protected = list(cfg.get("protected") or [])
    cwd = event.get("cwd")

    def is_protected(p: str) -> str | None:
        rel = rel_path(p, project, cwd)
        return rel if rel is not None and match_any(rel, protected) else None

    for seg in _SEGMENTS.split(cmd):
        for target in _REDIRECT.findall(seg):
            if hit := is_protected(target):
                return f"writing to {hit} is not allowed: it is protected"
        tok = _tokens(seg)
        while tok and re.fullmatch(r"\w+=.*", tok[0]):  # VAR=x cmd
            tok = tok[1:]
        if not tok:
            continue
        prog = os.path.basename(tok[0])
        if prog == "git" and (reason := _git_rule(tok)):
            return reason
        inplace = prog in ("sed", "perl") and any(re.fullmatch(r"-\w*i\S*|--in-place\S*", t) for t in tok)
        if inplace or prog in _WRITERS:
            args = tok[1:]
        elif prog == "cp":
            args = tok[-1:]
        else:
            continue
        for a in args:
            if not a.startswith("-") and (hit := is_protected(a)):
                return f"modifying {hit} with {prog} is not allowed: it is protected"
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
