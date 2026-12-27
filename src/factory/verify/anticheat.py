"""Anti-cheat on the change set pinned manifest..working tree (`changeset.compute`: content hashes against
a manifest taken before the agent ran; nothing the agent can write is trusted). Agents may not make checks
pass by weakening them:

- edits to protected paths, symlinks out of the worktree or into protected paths → blocker
- more skip markers or fewer assertions in a test file (whole file, base vs head, comments blanked), deleted
  test files (also renamed to a non-test name), test files breaking a `test_requires` rule (Go `TestMain`
  without `m.Run()`), oversized test/config files, new inline suppressions (`# noqa`, `//nolint`,
  `@ts-ignore`…),
  changes to verify config (CI, lint configs, `.factory/**`, dependency lockfiles, config sections of
  pyproject/package.json/go.mod, the Makefile when it carries a `verify` target) → major

A test file deleted and re-added elsewhere (same content, same name, or mostly the same lines) is a move.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

import yaml

from factory.models import Finding, Severity
from factory.verify.changeset import Change, ChangeSet
from factory.verify.globs import match, match_any
from factory.verify.install import ALWAYS_PROTECTED, HOOK_CONFIG, SETTINGS, render_settings
from factory.verify.profile import Profile, SectionRule, is_config, make_targets

MOVE_SIMILARITY = 0.6
_MAKE_VERIFY = re.compile(r"\bverify(-changed)?\b")
Patterns = list[re.Pattern[str]]


@dataclass
class FileDiff:
    """One logical file change (a move joins a deletion and an addition)."""

    old: str | None
    new: str | None
    base: str  # text at base ("" when added)
    head: str  # text now ("" when deleted)
    link: str | None = None  # symlink problem ("outside …") or "@<target>" for a symlink inside the worktree
    big: bool = False  # too large to hash (see changeset.BIG)
    added: list[tuple[int, str]] = field(default_factory=list)  # (head line no, text)
    removed: list[tuple[int, str]] = field(default_factory=list)  # (base line no, text)

    def __post_init__(self) -> None:
        a, b = self.base.splitlines(), self.head.splitlines()
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag != "equal":
                self.removed += [(i + 1, a[i]) for i in range(i1, i2)]
                self.added += [(j + 1, b[j]) for j in range(j1, j2)]

    @property
    def path(self) -> str:
        return self.new or self.old or "?"

    @property
    def paths(self) -> list[str]:
        return [p for p in dict.fromkeys((self.old, self.new)) if p]

    def first_line(self) -> int:
        return (self.added or self.removed or [(1, "")])[0][0]


def _similar(a: str, b: str) -> float:
    sa = {t.strip() for t in a.splitlines() if t.strip()}
    sb = {t.strip() for t in b.splitlines() if t.strip()}
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def _name(p: str) -> str:
    return p.rsplit("/", 1)[-1]


def _same_blob(a: Change, d: Change) -> bool:
    return a.head is not None and d.base is not None and a.head.digest == d.base.digest


def file_diffs(cs: ChangeSet, profile: Profile) -> list[FileDiff]:
    """FileDiffs of a change set; deleted test files are paired with an added file when it is a move."""
    deleted = [c for c in cs.changes if c.status == "deleted" and profile.is_test(c.path)]
    added = [c for c in cs.changes if c.status == "added"]
    out: list[FileDiff] = []
    paired: set[str] = set()
    big = {c.path for c in cs.changes if c.head is not None and c.head.mode == "big"}
    for d in deleted:
        base, ext = cs.base_text(d), _name(d.path).rsplit(".", 1)[-1]
        # candidates: same content, or text files sharing the extension (`x_test.go` → `x_test.go.bak` too)
        cands = [a for a in added if a.path not in paired and (_same_blob(a, d) or ext in _name(a.path))]

        def score(a: Change, base: str = base, d: Change = d) -> tuple[bool, bool, float]:
            return _same_blob(a, d), _name(a.path) == _name(d.path), _similar(base, cs.head_text(a))

        best = max(cands, key=score, default=None)
        if best and (score(best)[0] or score(best)[1] or score(best)[2] >= MOVE_SIMILARITY):
            paired.add(best.path)
            out.append(FileDiff(d.path, best.path, base, cs.head_text(best), _link(cs, best)))
        else:
            out.append(FileDiff(d.path, None, base, ""))
    for c in cs.changes:
        if c.path in paired or c in deleted:
            continue
        old = c.path if c.status != "added" else None
        new = c.path if c.status != "deleted" else None
        out.append(FileDiff(old, new, cs.base_text(c), cs.head_text(c), _link(cs, c), big=c.path in big))
    return out


def _link(cs: ChangeSet, c: Change) -> str | None:
    target = cs.link_target(c)
    if target is None:
        return None
    root = cs.root.resolve()
    if target != root and root not in target.parents:
        return f"symlink to {target} points outside the worktree"
    return "@" + (target.relative_to(root).as_posix() if target != root else ".")


def load_protected(text: str) -> list[str]:
    """`.factory/protected.yaml`: a list of globs, or `{paths: [globs]}`."""
    try:
        data = yaml.safe_load(text) if text.strip() else None
    except yaml.YAMLError:
        return []
    if isinstance(data, dict):
        data = data.get("paths") or data.get("protected")
    return [str(p) for p in data] if isinstance(data, list) else []


def _fid(rule: str, path: str) -> str:
    return f"AC-{rule}-{hashlib.sha1(path.encode()).hexdigest()[:8]}"  # no dots: ids get qualified


def _finding(rule: str, sev: Severity, f: FileDiff, line: int, msg: str) -> Finding:
    at = f"{f.path}:{line}"
    return Finding(
        id=_fid(rule, f.path), sev=sev, ref=f"anticheat:{rule}", at=at, msg=f"{at}: {msg}", source="anticheat"
    )


def blank_comments(text: str, profile: Profile, path: str = "") -> str:
    """`text` with comment contents replaced by spaces (line numbers kept). Not string-aware: good enough to
    stop `// t.Errorf(…)` from counting as an assertion."""
    line, block = profile.comments(path)
    out, i, n = [], 0, len(text)
    while i < n:
        hit = next(((o, c) for o, c in block if text.startswith(o, i)), None)
        if hit:
            end = text.find(hit[1], i + len(hit[0]))
            end = n if end < 0 else end + len(hit[1])
            out.append(re.sub(r"[^\n]", " ", text[i:end]))
            i = end
            continue
        if any(text.startswith(lc, i) for lc in line):
            end = text.find("\n", i)
            end = n if end < 0 else end
            out.append(" " * (end - i))
            i = end
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _hits(text: str, patterns: Patterns) -> list[tuple[int, str]]:
    return [(n, ln) for n, ln in enumerate(text.splitlines(), 1) if any(p.search(ln) for p in patterns)]


def _first_new(hits: list[tuple[int, str]], base: str) -> int:
    old = {ln.strip() for ln in base.splitlines()}
    return next((n for n, t in hits if t.strip() not in old), hits[-1][0])


@dataclass(frozen=True)
class _Rules:
    profile: Profile
    skip: Patterns
    raw_skip: Patterns
    new_file_skips: Patterns
    asserts: Patterns
    suppress: Patterns

    @classmethod
    def of(cls, p: Profile) -> _Rules:
        def comp(xs: Iterable[str]) -> Patterns:
            return [re.compile(x) for x in xs]

        return cls(
            p,
            comp(p.skip_markers),
            comp(p.raw_skip_markers),
            comp(p.new_file_skips),
            comp(p.assert_patterns),
            comp(p.suppress_patterns),
        )


def check(
    cs: ChangeSet,
    profile: Profile,
    *,
    protected: Iterable[str] = (),
    allow_config: bool | Iterable[str] = False,
    pristine: dict[str, str] | None = None,
) -> list[Finding]:
    """Anti-cheat findings. `allow_config`: True, or globs of config files the job may change.
    `pristine` {path: sha256}: protected files are judged against these authoritative copies (any difference,
    deletion, or a new file under a protected glob → blocker) instead of against the pin; they are exempt
    from the other rules while they match."""
    protected = list(protected)
    allowed = [] if isinstance(allow_config, bool) else list(allow_config)
    rules = _Rules.of(profile)
    out: list[Finding] = []
    guarded: set[str] = set()
    if pristine is not None:
        out, guarded = _pristine_rule(cs, protected, pristine)
        prot_tests = [p for p in pristine if profile.is_test(p)]
    else:
        prot_tests = [p for p in cs.base.files if match_any(p, protected) and profile.is_test(p)]
    protected_dirs = {_dir(p) for p in prot_tests}
    for f in file_diffs(cs, profile):
        if f.link and not f.link.startswith("@"):
            out.append(_finding("symlink", "blocker", f, 1, f.link + " (remove it)"))
            continue
        if f.link and match_any(f.link[1:], protected):
            out.append(_finding("symlink", "blocker", f, 1, f"symlink into protected path {f.link[1:]}"))
            continue
        if pristine is not None and any(p in guarded for p in f.paths):
            continue
        hit = None if pristine is not None else next((p for p in f.paths if match_any(p, protected)), None)
        if hit:
            msg = f"protected path {hit} was changed (revert it; protected files are written by humans/QA)"
            out.append(_finding("protected", "blocker", f, f.first_line(), msg))
            continue
        if f.paths in ([SETTINGS], [HOOK_CONFIG]) and _installed_ok(f, profile, protected):
            continue
        if f.big and (any(profile.is_test(p) or is_config(p, profile) for p in f.paths)):
            out.append(_finding("big", "major", f, 1, "oversized test/config file (cannot be checked)"))
            continue
        if any(profile.is_test(p) for p in f.paths):
            out += _test_rules(f, rules)
        if f.new is not None:
            out += _tamper_rules(f, profile, protected_dirs)
        if f.new is not None and rules.suppress:
            head = _hits(f.head, rules.suppress)
            if len(head) > len(_hits(f.base, rules.suppress)):
                n = _first_new(head, f.base)
                text = f.head.splitlines()[n - 1].strip()[:80]
                msg = f"new inline suppression `{text}` (fix the issue instead)"
                out.append(_finding("suppress", "major", f, n, msg))
        if (
            allow_config is not True
            and _config_change(f, profile)
            and not any(match_any(p, allowed) for p in f.paths)
        ):
            msg = "verify/CI/lint config changed (revert it; not allowed for this job)"
            out.append(_finding("config", "major", f, f.first_line(), msg))
    return out


def _dir(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _within(d: str, ancestor: str) -> bool:
    return not ancestor or d == ancestor or d.startswith(ancestor + "/")


def _tamper_rules(f: FileDiff, profile: Profile, protected_dirs: set[str]) -> list[Finding]:
    out: list[Finding] = []
    path = f.new or f.path
    is_test = profile.is_test(path)
    is_source = not is_test and not match_any(path, profile.test_areas)
    code = match_any(path, profile.format_globs)
    code_b = code_h = ""
    for r in profile.tamper:
        if not (match(path, r.glob) if r.glob else code):  # docs and other non-code files are not scanned
            continue
        if (
            (r.files == "test" and not is_test)
            or (r.files == "nontest" and is_test)
            or (r.files == "source" and not is_source)
        ):
            continue
        if r.protected_pkg and _dir(path) not in protected_dirs:
            continue
        if r.protected_scope and not any(_within(d, _dir(path)) for d in protected_dirs):
            continue
        if r.exempt and re.search(r.exempt, f.head):
            continue
        line = 0
        if r.changed:
            line = f.first_line() if f.added or f.removed or not f.old else 0
        elif r.pattern:
            if not code_h:
                code_b, code_h = blank_comments(f.base, profile, path), blank_comments(f.head, profile, path)
            base, head = (f.base, f.head) if r.raw else (code_b, code_h)
            if r.whole:
                if re.search(r.pattern, head) and not re.search(r.pattern, base):
                    line = 1
            else:
                pat = re.compile(r.pattern)
                hits = _hits(head, [pat])
                if len(hits) > len(_hits(base, [pat])):
                    line = _first_new([(k, f.head.splitlines()[k - 1]) for k, _ in hits], f.base)
        if line:
            text = f.head.splitlines()[line - 1].strip()[:60] if f.head.splitlines() else ""
            msg = f"{r.msg} (`{text}`)" if text and not r.whole else r.msg
            out.append(_finding(f"tamper-{r.name}", "major", f, line, msg))
    return out


def _pristine_rule(
    cs: ChangeSet, globs: list[str], pristine: dict[str, str]
) -> tuple[list[Finding], set[str]]:
    """Protected files vs their pristine copies. Returns findings and the paths the other rules skip."""
    out: list[Finding] = []
    paths = set(pristine) | {p for p in cs.head if match_any(p, globs)}
    for p in sorted(paths):
        head = cs.head.get(p)
        want = pristine.get(p)
        if want is None:
            msg = "new file under a protected path (protected files are written by humans/QA)"
        elif head is None:
            msg = "protected file deleted (restore it)"
        elif head.digest != want:
            msg = "protected file changed (revert it; `factory verify accept-protected` is for humans)"
        else:
            continue
        data = cs.store.get(want) if want else None
        now = cs.head_text(Change(p, "modified", None, head)) if head is not None else ""
        f = FileDiff(p, p, data.decode("utf-8", "replace") if data else "", now)
        out.append(_finding("protected", "blocker", f, f.first_line(), msg))
    return out, paths


def _test_rules(f: FileDiff, r: _Rules) -> list[Finding]:
    p = r.profile
    if f.new is None:
        return [_finding("deleted", "major", f, 1, "test file deleted (restore it; fix code, not tests)")]
    if f.old and p.is_test(f.old) and not p.is_test(f.new):
        msg = f"test file {f.old} renamed to a non-test name (restore it)"
        return [_finding("deleted", "major", f, 1, msg)]
    out: list[Finding] = []
    base_c, head_c = blank_comments(f.base, p, f.path), blank_comments(f.head, p, f.path)
    head_raw = _hits(f.head, r.raw_skip)
    if f.old is None:
        head_raw = [(n, ln) for n, ln in head_raw if not any(x.search(ln) for x in r.new_file_skips)]
    head_skips = sorted(_hits(head_c, r.skip) + head_raw)
    if len(head_skips) > len(_hits(base_c, r.skip)) + len(_hits(f.base, r.raw_skip)):
        lines = f.head.splitlines()
        n = _first_new([(k, lines[k - 1]) for k, _ in head_skips], f.base)
        msg = f"new skip marker `{lines[n - 1].strip()[:80]}` (remove it)"
        out.append(_finding("skip", "major", f, n, msg))
    for req in p.test_requires:
        if re.search(req.when, head_c) and not re.search(req.require, head_c):
            line = next((n for n, ln in enumerate(head_c.splitlines(), 1) if re.search(req.when, ln)), 1)
            out.append(_finding("requires", "major", f, line, req.msg))
    before, after = len(_hits(base_c, r.asserts)), len(_hits(head_c, r.asserts))
    if after < before:
        line = (f.added or f.removed or [(1, "")])[0][0]
        msg = f"assertions in this test file dropped from {before} to {after} (restore them)"
        out.append(_finding("asserts", "major", f, line, msg))
    return out


def _owners(text: str, lines: Iterable[int], header: re.Pattern[str]) -> set[str]:
    """Section owning each given 1-based line (last header at or before it)."""
    want, owners, cur = set(lines), set(), ""
    for n, ln in enumerate(text.splitlines(), 1):
        if m := header.match(ln):
            cur = m.group(1)
        if n in want:
            owners.add(cur)
    return owners


def _section_change(f: FileDiff, rule: SectionRule) -> bool:
    if rule.lines and any(re.search(rule.lines, t) for _, t in f.added + f.removed):
        return True
    if rule.header and rule.sections:
        h = re.compile(rule.header)
        owners = _owners(f.base, (n for n, _ in f.removed), h) | _owners(f.head, (n for n, _ in f.added), h)
        return any(re.search(rule.sections, o) for o in owners)
    return False


def _config_change(f: FileDiff, profile: Profile) -> bool:
    if any(is_config(p, profile) for p in f.paths):
        return True
    for p in f.paths:
        if match(p, "Makefile") or match(p, "*.mk"):
            # with a verify target the repo contract is in use: any Makefile change can change what it runs
            if {"verify", "verify-changed"} & make_targets(f.base):
                return True
            return any(_MAKE_VERIFY.search(t) for _, t in f.added + f.removed)
    return any(match(p, r.glob) and _section_change(f, r) for r in profile.config_sections for p in f.paths)


def _installed_ok(f: FileDiff, profile: Profile, protected: list[str]) -> bool:
    """The file is exactly what `factory verify install-hooks` writes."""
    try:
        head = json.loads(f.head)
        base = json.loads(f.base) if f.base.strip() else {}
    except ValueError:
        return False
    if f.paths == [SETTINGS]:
        return isinstance(base, dict) and head == render_settings(base)
    globs = head.get("protected") if isinstance(head, dict) else None
    return (
        isinstance(globs, list)
        and set(head) == {"protected", "format", "format_globs", "deny_paths"}
        and isinstance(head["deny_paths"], list)
        and head["format"] == profile.format
        and head["format_globs"] == list(profile.format_globs)
        and {*ALWAYS_PROTECTED, *protected} <= set(globs)
    )
