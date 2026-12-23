"""Anti-cheat on the diff base..working tree (untracked included): agents may not make checks pass by
weakening them. Rules (ARCHITECTURE §6, verify spec §3):

- edits to protected paths → blocker
- new skip markers in test files, net loss of assertions in a test file, deleted test files,
  changes to verify config (CI, lint configs, `.factory/**`, Makefile `verify` targets) → major

A test file deleted and re-added elsewhere (git rename, or an untracked copy with the same name or mostly the
same lines) is a move: judged as one modified file, not a deletion.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

import yaml

from factory.models import Finding, Severity
from factory.verify.globs import match, match_any
from factory.verify.profile import Profile, is_config

# Written by `factory verify install-hooks`; not the agent's doing.
INSTALLED_FILES = frozenset({".claude/settings.json", ".claude/factory-hooks.json"})
MOVE_SIMILARITY = 0.6
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)$")
_MAKE_VERIFY = re.compile(r"\bverify(-changed)?\b")
_TARGET = re.compile(r"^([A-Za-z0-9_./%-]+)\s*:(?!=)")

FileStatus = Literal["added", "deleted", "modified", "renamed"]


@dataclass
class FileDiff:
    old: str | None
    new: str | None
    status: FileStatus = "modified"
    added: list[tuple[int, str]] = field(default_factory=list)  # (new line no, text)
    removed: list[tuple[int, str]] = field(default_factory=list)  # (old line no, text)
    owners: set[str] = field(default_factory=set)  # Makefile-style `target:` enclosing each changed line

    @property
    def path(self) -> str:
        return self.new or self.old or "?"

    @property
    def paths(self) -> list[str]:
        return [p for p in dict.fromkeys((self.old, self.new)) if p]

    def first_line(self) -> int:
        return (self.added or self.removed or [(1, "")])[0][0]


def _unquote(p: str) -> str:
    p = p.strip()
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1].encode().decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return p


def _side(p: str) -> str | None:
    p = _unquote(p)
    if p == "/dev/null":
        return None
    return p[2:] if p[:2] in ("a/", "b/") else p


def parse_diff(text: str) -> list[FileDiff]:
    """Unified git diff (`git diff base`, plus `--no-index /dev/null <file>` blocks for untracked files)."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_no = new_no = 0
    in_hunk = False
    owner = ""
    for line in text.splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :]
            i = rest.rfind(" b/")
            old, new = (_side(rest[:i]), _side(rest[i + 1 :])) if i > 0 else (None, None)
            cur = FileDiff(old=old, new=new)
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            continue
        if in_hunk and line[:1] in ("+", "-", " ", "\\"):
            if m := _TARGET.match(line[1:]):
                owner = m.group(1)
            if line[:1] in "+-":
                cur.owners.add(owner)
            if line.startswith("+"):
                cur.added.append((new_no, line[1:]))
                new_no += 1
            elif line.startswith("-"):
                cur.removed.append((old_no, line[1:]))
                old_no += 1
            elif line.startswith(" "):
                old_no, new_no = old_no + 1, new_no + 1
            continue
        in_hunk = False
        if m := _HUNK.match(line):
            old_no, new_no, in_hunk = int(m.group(1)), int(m.group(2)), True
            owner = m2.group(1) if (m2 := _TARGET.match(m.group(3))) else ""
        elif line.startswith("new file mode"):
            cur.status, cur.old = "added", None
        elif line.startswith("deleted file mode"):
            cur.status, cur.new = "deleted", None
        elif line.startswith("rename from "):
            cur.status, cur.old = "renamed", _unquote(line[len("rename from ") :])
        elif line.startswith("rename to "):
            cur.status, cur.new = "renamed", _unquote(line[len("rename to ") :])
        elif line.startswith("--- "):
            cur.old = _side(line[4:]) if cur.status != "renamed" else cur.old
        elif line.startswith("+++ "):
            cur.new = _side(line[4:]) if cur.status != "renamed" else cur.new
    for f in files:  # --no-index blocks have no "new file mode" for some git versions
        if f.old is None and f.new is not None:
            f.status = "added"
        elif f.new is None and f.old is not None:
            f.status = "deleted"
    return files


def _similar(a: Iterable[tuple[int, str]], b: Iterable[tuple[int, str]]) -> float:
    sa = {t.strip() for _, t in a if t.strip()}
    sb = {t.strip() for _, t in b if t.strip()}
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def join_moves(files: list[FileDiff], profile: Profile) -> list[FileDiff]:
    """Pair deleted test files with added test files (same name, or mostly the same lines) into renames."""
    deleted = [f for f in files if f.status == "deleted" and profile.is_test(f.path)]
    added = [f for f in files if f.status == "added" and profile.is_test(f.path)]
    out = [f for f in files if f not in deleted and f not in added]
    for d in deleted:
        name = d.path.rsplit("/", 1)[-1]

        def score(a: FileDiff, d: FileDiff = d, name: str = name) -> tuple[bool, float]:
            return a.path.rsplit("/", 1)[-1] == name, _similar(d.removed, a.added)

        best = max(added, key=score, default=None)
        if best and (score(best)[0] or score(best)[1] >= MOVE_SIMILARITY):
            added.remove(best)
            out.append(FileDiff(d.old, best.new, "renamed", best.added, d.removed, best.owners))
        else:
            out.append(d)
    return out + added


def load_protected(text: str) -> list[str]:
    """`.factory/protected.yaml`: a list of globs, or `{paths: [globs]}`."""
    data = yaml.safe_load(text) if text.strip() else None
    if isinstance(data, dict):
        data = data.get("paths") or data.get("protected")
    return [str(p) for p in data] if isinstance(data, list) else []


def _fid(rule: str, path: str) -> str:
    return f"AC-{rule}-{hashlib.sha1(path.encode()).hexdigest()[:8]}"  # no dots: ids get qualified


def _finding(rule: str, sev: Severity, f: FileDiff, line: int, msg: str) -> Finding:
    at = f"{f.path}:{line}"
    return Finding(id=_fid(rule, f.path), sev=sev, ref=f"anticheat:{rule}", at=at, msg=f"{at}: {msg}",
                   source="anticheat")


def _matches(lines: list[tuple[int, str]], patterns: Iterable[re.Pattern[str]]) -> list[tuple[int, str]]:
    pats = list(patterns)
    return [(n, t) for n, t in lines if any(p.search(t) for p in pats)]


def check(
    diff_text: str,
    profile: Profile,
    *,
    protected: Iterable[str] = (),
    allow_config: bool | Iterable[str] = False,
) -> list[Finding]:
    """Anti-cheat findings for a diff. `allow_config`: True, or globs of config files the job may change."""
    protected = list(protected)
    allowed = [] if isinstance(allow_config, bool) else list(allow_config)
    skip_res = [re.compile(p) for p in profile.skip_markers]
    assert_res = [re.compile(p) for p in profile.assert_patterns]
    out: list[Finding] = []
    for f in join_moves(parse_diff(diff_text), profile):
        if all(p in INSTALLED_FILES for p in f.paths):
            continue
        hit = next((p for p in f.paths if match_any(p, protected)), None)
        if hit:
            msg = f"protected path {hit} was changed (revert it; protected files are written by humans/QA)"
            out.append(_finding("protected", "blocker", f, f.first_line(), msg))
            continue
        if any(profile.is_test(p) for p in f.paths):
            out += _test_rules(f, skip_res, assert_res)
        if allow_config is not True and _config_change(f, profile) and not any(
            match_any(p, allowed) for p in f.paths
        ):
            out.append(_finding("config", "major", f, f.first_line(),
                                "verify/CI/lint config changed (revert it; not allowed for this job)"))
    return out


Patterns = list[re.Pattern[str]]


def _test_rules(f: FileDiff, skip_res: Patterns, assert_res: Patterns) -> list[Finding]:
    if f.status == "deleted":
        return [_finding("deleted", "major", f, 1, "test file deleted (restore it; fix code, not tests)")]
    out: list[Finding] = []
    new_skips, old_skips = _matches(f.added, skip_res), _matches(f.removed, skip_res)
    if len(new_skips) > len(old_skips):
        n, text = new_skips[0]
        out.append(_finding("skip", "major", f, n, f"new skip marker `{text.strip()[:80]}` (remove it)"))
    added, removed = len(_matches(f.added, assert_res)), len(_matches(f.removed, assert_res))
    if removed > added:
        line = (f.removed or [(1, "")])[0][0]
        msg = f"assertions dropped from {removed} to {added} in the changed lines (restore them)"
        out.append(_finding("asserts", "major", f, line, msg))
    return out


def _config_change(f: FileDiff, profile: Profile) -> bool:
    if any(is_config(p, profile) for p in f.paths):
        return True
    if any(match(p, "Makefile") or match(p, "*.mk") for p in f.paths):  # only its verify targets
        changed = [t for _, t in f.added + f.removed] + sorted(f.owners)
        return any(_MAKE_VERIFY.search(t) for t in changed)
    return False
