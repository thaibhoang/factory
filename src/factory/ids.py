"""Sortable unique IDs (ULID-like: 48-bit ms timestamp + 80 random bits, Crockford base32, 26 chars)."""

from __future__ import annotations

import secrets
import time
from datetime import datetime

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _b32(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_id(prefix: str = "", at: datetime | None = None) -> str:
    """New ID, lexicographically sortable by creation time. `at` lets callers use the Clock port."""
    ms = int(at.timestamp() * 1000) if at is not None else time.time_ns() // 1_000_000
    return prefix + _b32(ms & ((1 << 48) - 1), 10) + _b32(secrets.randbits(80), 16)
