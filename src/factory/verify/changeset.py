"""The change set base..working tree, computed without trusting the repo's index, config, attributes, diff
drivers, textconv, hooks or ignore files: every file on disk (untracked and ignored included, `.git` excluded)
is hashed as a git blob and compared with `git ls-tree -r <base sha>`. Base contents come from
`git cat-file blob <hash>`. Git runs with system/global config off, no hooks and no replace objects.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from factory.ports import Proc

GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.attributesFile=/dev/null",
       "-c", "core.fsmonitor=false")
# Untracked dependency/cache dirs are not hashed (size); tracked ones are. Their contents are not part of the
# change set. TODO(v2): verify dependency dirs against a lockfile (the sandbox image should install them).
UNHASHED_DIRS = frozenset(
    {"node_modules", ".venv", "venv", ".tox", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
MAX_FILES = 100_000
MAX_TEXT_BYTES = 2_000_000

Status = Literal["added", "deleted", "modified"]


class ChangeSetError(RuntimeError):
    pass


@dataclass(frozen=True)
class Entry:
    hash: str
    link: bool = False  # symlink (git mode 120000)


@dataclass(frozen=True)
class Change:
    path: str
    status: Status
    base: Entry | None
    head: Entry | None


def git(proc: Proc, cwd: Path, *args: str, timeout_s: float = 60) -> tuple[int, str]:
    r = proc.run([*GIT, *args], cwd=cwd, env=dict(GIT_ENV), timeout_s=timeout_s)
    return r.exit_code, r.stdout


def resolve(proc: Proc, cwd: Path, ref: str) -> str | None:
    code, out = git(proc, cwd, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    return out.strip() if code == 0 and out.strip() else None


def merge_base(proc: Proc, cwd: Path, ref: str) -> str | None:
    code, out = git(proc, cwd, "merge-base", "--end-of-options", ref, "HEAD")
    return out.strip() if code == 0 and out.strip() else None


def is_ancestor(proc: Proc, cwd: Path, sha: str) -> bool:
    return git(proc, cwd, "merge-base", "--is-ancestor", sha, "HEAD")[0] == 0


def base_tree(proc: Proc, cwd: Path, sha: str) -> dict[str, Entry]:
    code, out = git(proc, cwd, "ls-tree", "-r", "-z", "--full-tree", sha)
    if code != 0:
        raise ChangeSetError(f"git ls-tree {sha} failed in {cwd}")
    tree: dict[str, Entry] = {}
    for rec in out.split("\0"):
        if not rec:
            continue
        meta, _, path = rec.partition("\t")
        mode, kind, obj = meta.split()
        if kind == "blob":  # submodules (commit) are not ours to check
            tree[path] = Entry(obj, mode == "120000")
    return tree


def _blob_hash(data: bytes, algo: str) -> str:
    h = hashlib.new(algo)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def work_tree(root: Path, algo: str = "sha1", tracked_dirs: frozenset[str] = frozenset()) -> dict[str, Entry]:
    """Every file and symlink under `root` as git would hash it (raw bytes: no filters, no attributes)."""
    out: dict[str, Entry] = {}
    for dirpath, dirs, files in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        keep = []
        for d in sorted(dirs):
            rel = (rel_dir / d).as_posix()
            if d == ".git":
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                files.append(d)  # a symlink to a directory is a file entry for git
            elif d not in UNHASHED_DIRS or rel in tracked_dirs:
                keep.append(d)
        dirs[:] = keep
        for f in files:
            full = os.path.join(dirpath, f)
            rel = (rel_dir / f).as_posix()
            if os.path.islink(full):
                out[rel] = Entry(_blob_hash(os.fsencode(os.readlink(full)), algo), True)
            elif os.path.isfile(full):
                with open(full, "rb") as fh:
                    out[rel] = Entry(_blob_hash(fh.read(), algo))
            if len(out) > MAX_FILES:
                raise ChangeSetError(f"more than {MAX_FILES} files in {root}")
    return out


@dataclass
class ChangeSet:
    """Changes of the working tree against the base commit, plus lazy base/head text."""

    proc: Proc
    root: Path
    base_sha: str
    changes: list[Change]
    _base_text: dict[str, str] = field(default_factory=dict)

    @property
    def paths(self) -> list[str]:
        """Changed paths that still exist (input of `scope: changed` steps)."""
        return [c.path for c in self.changes if c.status != "deleted"]

    def base_text(self, c: Change) -> str:
        if c.base is None:
            return ""
        if c.base.hash not in self._base_text:
            code, out = git(self.proc, self.root, "cat-file", "blob", c.base.hash)
            self._base_text[c.base.hash] = out if code == 0 else ""
        return self._base_text[c.base.hash]

    def head_text(self, c: Change) -> str:
        p = self.root / c.path
        if c.head is None or c.head.link or not p.is_file():
            return os.readlink(p) if c.head is not None and c.head.link else ""
        data = p.read_bytes()[:MAX_TEXT_BYTES]
        return "" if b"\0" in data[:8192] else data.decode("utf-8", "replace")

    def link_target(self, c: Change) -> Path | None:
        """Resolved target of a changed symlink (None when it is not a symlink)."""
        if c.head is None or not c.head.link:
            return None
        return (self.root / c.path).parent.joinpath(os.readlink(self.root / c.path)).resolve()


def compute(proc: Proc, root: Path, base_sha: str) -> ChangeSet:
    base = base_tree(proc, root, base_sha)
    algo = "sha256" if len(base_sha) == 64 else "sha1"
    tracked_dirs = frozenset(str(Path(p).parent.as_posix()) for p in base)
    tracked_dirs = frozenset(d for p in tracked_dirs for d in _prefixes(p))
    head = work_tree(root, algo, tracked_dirs)
    changes = []
    for path in sorted(base.keys() | head.keys()):
        b, h = base.get(path), head.get(path)
        if b == h:
            continue
        status: Status = "added" if b is None else "deleted" if h is None else "modified"
        changes.append(Change(path, status, b, h))
    return ChangeSet(proc, root, base_sha, changes)


def _prefixes(d: str) -> list[str]:
    parts = d.split("/")
    return ["/".join(parts[: i + 1]) for i in range(len(parts)) if parts[0] != "."]
