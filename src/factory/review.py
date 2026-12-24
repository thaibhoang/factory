"""Read a file an agent wrote so that a human can review it. The worktree is not trusted: links are resolved
and nothing outside it, and nothing but a regular file of text, is ever returned."""

from __future__ import annotations

import os
import stat
from pathlib import Path

MAX_BYTES = 1024 * 1024


def read_bytes(root: Path, rel: str, *, limit: int) -> tuple[bytes | None, str | None]:
    """`(content, None)`, or `(None, reason)`: outside, missing, not_a_file or too_large."""
    try:
        base = Path(os.path.realpath(root, strict=True))
        # not Path.resolve: on Python 3.12 it raises RuntimeError for a symlink loop
        real = Path(os.path.realpath(root / rel, strict=True))
        if not real.is_relative_to(base):
            return None, "outside"
        if not stat.S_ISREG(os.stat(real).st_mode):
            return None, "not_a_file"
        # an agent may swap the file for a link or a FIFO after the check: check what was really opened
        fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None, "not_a_file"
            if not Path(os.readlink(f"/proc/self/fd/{fd}")).is_relative_to(base):
                return None, "outside"
            raw = f.read(limit + 1)
    except (FileNotFoundError, NotADirectoryError):
        return None, "missing"
    except OSError:  # a link loop, no permission, a socket, …
        return None, "not_a_file"
    if len(raw) > limit:
        return None, "too_large"
    return raw, None


def read_text(root: Path, rel: str) -> tuple[str | None, str | None]:
    """`(text, None)`, or `(None, reason)`: those of `read_bytes`, or not_text."""
    raw, reason = read_bytes(root, rel, limit=MAX_BYTES)
    if raw is None:
        return None, reason
    if b"\0" in raw:
        return None, "not_text"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "not_text"
