"""Baseline manifests and change sets that trust nothing the agent can write.

At pin time (plan_run, **before** the agent runs) the worktree is scanned into a `Manifest` {path: sha256,
mode} and every file's bytes (≤ STORE_MAX) are copied into a content-addressed `ObjectStore` in the factory
state dir (re-hashed on every read). After the run the worktree is scanned again and compared with that
manifest only: no git call touches the agent-writable repo after the agent ran (no objects, refs, shallow,
grafts, index or config). Git runs at pin time only (merge-base, ignored paths), under a clean git env.

Scanning: the root `.git` and root dependency dirs (rebuilt by the factory from lockfiles, never used by the
checks) are skipped; tool caches are skipped anywhere (the checks never read them). Inside paths that were
git-ignored at pin time only "dangerous" files (tests, config, conftest, `*.pth`, …) are tracked.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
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
GIT = (
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.fsmonitor=false",
)
ROOT_DEP_DIRS = frozenset({"node_modules", ".venv", "venv", ".tox", ".bundle", "vendor/bundle"})
CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
MAX_FILES = 100_000  # non-ignored files
STORE_MAX = 2 * 1024 * 1024  # bytes kept for diffs; also the text window of base and head
BIG = 256 * 1024 * 1024  # larger files are not hashed: digest "big:<size>"
CHUNK = 1024 * 1024

Mode = Literal["file", "exec", "link", "big"]
Status = Literal["added", "deleted", "modified"]
PathPred = Callable[[str], bool]


def _yes(path: str) -> bool:
    return True


class ChangeSetError(RuntimeError):
    pass


class TamperError(ChangeSetError):
    """Something the factory stored does not match its hash."""


def git(
    proc: Proc, cwd: Path, *args: str, timeout_s: float = 60, env: dict[str, str] | None = None
) -> tuple[int, str]:
    r = proc.run([*GIT, *args], cwd=cwd, env={**GIT_ENV, **(env or {})}, timeout_s=timeout_s)
    return r.exit_code, r.stdout


def resolve(proc: Proc, cwd: Path, ref: str) -> str | None:
    code, out = git(proc, cwd, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    return out.strip() if code == 0 and out.strip() else None


def merge_base(proc: Proc, cwd: Path, ref: str) -> str | None:
    code, out = git(proc, cwd, "merge-base", "--end-of-options", ref, "HEAD")
    return out.strip() if code == 0 and out.strip() else None


def ignored_paths(proc: Proc, cwd: Path) -> tuple[str, ...]:
    """Git-ignored files and dirs (dirs end with `/`) at pin time; empty outside a git repo."""
    code, out = git(proc, cwd, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    return tuple(sorted(p for p in out.split("\0") if p)) if code == 0 else ()


def under(path: str, prefixes: Iterable[str]) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in prefixes)


class ObjectStore:
    """Content-addressed copies (sha256) in the factory state dir; every read is re-hashed."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, digest: str) -> Path:
        return self.root / digest[:2] / digest[2:]

    def put(self, digest: str, data: bytes) -> None:
        p = self._path(digest)
        if p.exists():
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, p)

    def get(self, digest: str) -> bytes | None:
        p = self._path(digest)
        if not p.is_file():
            return None
        data = p.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise TamperError(f"stored object {digest[:12]} does not match its hash")
        return data


@dataclass(frozen=True)
class Entry:
    digest: str
    mode: Mode = "file"


@dataclass(frozen=True)
class Manifest:
    files: dict[str, Entry]
    ignored: tuple[str, ...] = ()
    base_sha: str = ""

    def dumps(self) -> str:
        files = {p: [e.digest, e.mode] for p, e in sorted(self.files.items())}
        return json.dumps(
            {"base_sha": self.base_sha, "ignored": list(self.ignored), "files": files}, sort_keys=True
        )

    @property
    def id(self) -> str:
        return hashlib.sha256(self.dumps().encode()).hexdigest()

    @classmethod
    def loads(cls, text: str) -> Manifest:
        d = json.loads(text)
        return cls({p: Entry(v[0], v[1]) for p, v in d["files"].items()}, tuple(d["ignored"]), d["base_sha"])

    def save(self, store: ObjectStore) -> str:
        """Stored like any object: the id is the hash of its bytes."""
        store.put(self.id, self.dumps().encode())
        return self.id

    @classmethod
    def load(cls, store: ObjectStore, mid: str) -> Manifest:
        data = store.get(mid)
        if data is None:
            raise ChangeSetError(f"manifest {mid[:12]} not found")
        return cls.loads(data.decode())


def _hash_file(full: str, size: int, store: ObjectStore | None) -> Entry:
    if size > BIG:
        return Entry(f"big:{size}", "big")
    h, keep = hashlib.sha256(), bytearray()
    with open(full, "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
            if size <= STORE_MAX:
                keep += chunk
    digest = h.hexdigest()
    if store is not None and size <= STORE_MAX:
        store.put(digest, bytes(keep))
    return Entry(digest, "exec" if os.stat(full).st_mode & 0o111 else "file")


def scan(
    root: Path,
    *,
    ignored: Iterable[str] = (),
    dangerous: PathPred = _yes,
    store: ObjectStore | None = None,
) -> dict[str, Entry]:
    """Every file and symlink under `root` (see the module doc for what is skipped)."""
    ignored = tuple(ignored)
    out: dict[str, Entry] = {}
    counted = 0
    for dirpath, dirs, files in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir + "/"
        keep = []
        for d in sorted(dirs):
            rel = rel_dir + d
            if (not rel_dir and d == ".git") or rel in ROOT_DEP_DIRS or d in CACHE_DIRS:
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                files.append(d)  # a symlink to a directory is a file entry
            else:
                keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            rel = rel_dir + f
            if rel in ROOT_DEP_DIRS:
                continue  # e.g. node_modules as a symlink to a shared or factory dependency dir
            if under(rel, ignored) and not dangerous(rel):
                continue
            full = os.path.join(dirpath, f)
            if os.path.islink(full):
                target = os.fsencode(os.readlink(full))
                digest = hashlib.sha256(target).hexdigest()
                if store is not None:
                    store.put(digest, target)
                out[rel] = Entry(digest, "link")
            elif os.path.isfile(full):
                out[rel] = _hash_file(full, os.path.getsize(full), store)
            else:
                continue
            if not under(rel, ignored):
                counted += 1
                if counted > MAX_FILES:
                    raise ChangeSetError(f"more than {MAX_FILES} files in {root}")
    return out


@dataclass(frozen=True)
class Change:
    path: str
    status: Status
    base: Entry | None
    head: Entry | None


@dataclass
class ChangeSet:
    """Changes of the working tree against the pinned manifest."""

    root: Path
    store: ObjectStore
    base: Manifest
    head: dict[str, Entry]
    changes: list[Change]
    always_text: PathPred = _yes

    @property
    def paths(self) -> list[str]:
        """Changed paths that exist and were not git-ignored at pin time (input of `scope: changed` steps)."""
        return [
            c.path for c in self.changes if c.status != "deleted" and not under(c.path, self.base.ignored)
        ]

    def head_manifest(self) -> Manifest:
        return Manifest(dict(self.head), self.base.ignored, self.base.base_sha)

    def _text(self, data: bytes, path: str) -> str:
        data = data[:STORE_MAX]
        if b"\0" in data[:8192] and not self.always_text(path):
            return ""
        return data.decode("utf-8", "replace")

    def base_text(self, c: Change) -> str:
        if c.base is None or c.base.mode == "big":
            return ""
        data = self.store.get(c.base.digest)
        return self._text(data, c.path) if data is not None else ""

    def head_text(self, c: Change) -> str:
        p = self.root / c.path
        if c.head is None or c.head.mode == "big":
            return ""
        if c.head.mode == "link":
            return os.readlink(p)
        with open(p, "rb") as fh:
            return self._text(fh.read(STORE_MAX), c.path)

    def link_target(self, c: Change) -> Path | None:
        """Resolved target of a changed symlink (None when it is not a symlink)."""
        if c.head is None or c.head.mode != "link":
            return None
        return (self.root / c.path).parent.joinpath(os.readlink(self.root / c.path)).resolve()


def compute(
    root: Path,
    base: Manifest,
    store: ObjectStore,
    *,
    dangerous: PathPred = _yes,
    always_text: PathPred = _yes,
) -> ChangeSet:
    head = scan(root, ignored=base.ignored, dangerous=dangerous, store=store)
    changes = []
    for path in sorted(base.files.keys() | head.keys()):
        b, h = base.files.get(path), head.get(path)
        if b == h:
            continue
        status: Status = "added" if b is None else "deleted" if h is None else "modified"
        changes.append(Change(path, status, b, h))
    return ChangeSet(root, store, base, head, changes, always_text)


def pin_worktree(
    proc: Proc, root: Path, base_sha: str, store: ObjectStore, dangerous: PathPred = _yes
) -> Manifest:
    """Manifest of the worktree as it is now (call before the agent runs)."""
    ignored = ignored_paths(proc, root)
    return Manifest(scan(root, ignored=ignored, dangerous=dangerous, store=store), ignored, base_sha)


def pin_commit(proc: Proc, root: Path, sha: str, store: ObjectStore, dangerous: PathPred = _yes) -> Manifest:
    """Manifest of commit `sha` (the CLI, where a human names the base): checked out into a temp dir with a
    private index. Ignored paths come from the worktree."""
    tmp = Path(tempfile.mkdtemp(prefix="verify-pin-"))
    try:
        env = {"GIT_INDEX_FILE": str(tmp / ".index")}
        out_dir = tmp / "tree"
        out_dir.mkdir()
        if (
            git(proc, root, "read-tree", sha, env=env)[0] != 0
            or git(proc, root, f"--work-tree={out_dir}", "checkout-index", "-a", "-f", env=env)[0] != 0
        ):
            raise ChangeSetError(f"cannot check out {sha} in {root}")
        ignored = ignored_paths(proc, root)
        return Manifest(scan(out_dir, ignored=ignored, dangerous=dangerous, store=store), ignored, sha)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
