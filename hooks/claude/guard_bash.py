#!/usr/bin/env python3
"""PreToolUse(Bash): deny `git push`, `git commit --no-verify`/`-n`, git state/config tricks (`git config`,
`update-index`, `update-ref`, `replace`, `branch -f`, `core.hooksPath`) and shell writes into protected paths
(`sed -i`, redirection, tee, dd, rm/mv/cp/truncate, inline python/node/ruby/perl code naming a protected path).
`cd` is followed; an unresolvable `cd` makes any later write a deny. The anti-cheat is the backstop."""

from __future__ import annotations

import os
import re
import shlex
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import deny, load_config, match_any, project_dir, read_event, rel_path  # noqa: E402

_SEGMENTS = re.compile(r"&&|\|\||[;|&\n()`]|\$\(")
_REDIRECT = re.compile(r"""(?:\d?>>?|&>>?|>\|)\s*("[^"]*"|'[^']*'|[^\s;&|<>()]+)""")
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
_WRITERS = {"rm", "mv", "truncate", "tee", "unlink", "shred", "ln", "install", "chmod"}
_INLINE_RE = re.compile(r"\b(python[0-9.]*|node|ruby|perl|php|deno|bun)\b[^;&|]*\s(-c|-e|-p|--eval)\b")
_GIT_DENY = {
    "push": "git push is not allowed: the factory pushes and merges",
    "config": "git config is not allowed in factory runs",
    "update-index": "git update-index is not allowed (it hides changes from the checks)",
    "update-ref": "git update-ref is not allowed",
    "replace": "git replace is not allowed",
    "filter-branch": "rewriting history is not allowed",
}
_PATHISH = re.compile(r"[\w@+.,/-]*[\w/][\w@+.,/-]*")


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
    if sub in _GIT_DENY:
        return _GIT_DENY[sub]
    if sub == "branch" and any(a in ("-f", "--force", "-D", "-M", "-C") for a in args):
        return "forcing branches is not allowed"
    if sub == "commit":
        for a in args:
            if a == "--no-verify" or (re.fullmatch(r"-[a-zA-Z]+", a) and "n" in a and not a.startswith("-m")):
                return "git commit --no-verify is not allowed: fix what the hooks report"
    return None


def decide(event: dict[str, Any], cfg: dict[str, Any], project: str) -> str | None:
    cmd = str((event.get("tool_input") or {}).get("command") or "")
    # the agent's own worktree lives under the state dir: its absolute path is allowed (not with `/..`)
    seen = cmd
    for p in {project.rstrip("/"), os.path.realpath(project)}:
        if p and p != "/":
            seen = re.sub(re.escape(p) + r"(?![^/\s'\"])(?!/\.\.)", "", seen)
    for d in cfg.get("deny_paths") or []:  # any mention of the factory state dir (read or write)
        d = str(d).rstrip("/")
        if d and d in seen:
            return "the factory's state dir is off limits"
    protected = list(cfg.get("protected") or [])
    cwd: str | None = str(event.get("cwd") or project)

    def is_protected(p: str) -> str | None:
        p = p.strip("'\"")
        if cwd is None:  # after an unresolvable `cd`: every relative path is suspect
            return p if not os.path.isabs(p) and p not in ("/dev/null", "-") else None
        rel = rel_path(p, project, cwd)
        return rel if rel is not None and match_any(rel, protected) else None

    if _INLINE_RE.search(cmd):  # inline code: any path-like word naming a protected path
        for lit in _PATHISH.findall(cmd):
            if hit := is_protected(lit):
                return f"inline code touching {hit} is not allowed: it is protected"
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
        if prog == "cd":
            dest = tok[1] if len(tok) > 1 else "~"
            ok = cwd is not None and not re.search(r"[$`~*?]", dest) and dest != "-"
            cwd = os.path.normpath(os.path.join(cwd, dest)) if ok and cwd is not None else None
            continue
        if prog == "git" and (reason := _git_rule(tok)):
            return reason
        inplace = prog in ("sed", "perl") and any(re.fullmatch(r"-\w*i\S*|--in-place\S*", t) for t in tok)
        if inplace or prog in _WRITERS:
            args = tok[1:]
        elif prog == "cp":
            args = tok[-1:]
        elif prog == "dd":
            args = [t[3:] for t in tok if t.startswith("of=")]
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
