"""SQLite connection: WAL, busy_timeout, ordered migrations under a file lock."""

from __future__ import annotations

import fcntl
import logging
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

log = logging.getLogger(__name__)

_MIGRATION_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
BUSY_TIMEOUT_MS = 10_000


def migration_files() -> list[tuple[int, str, str]]:
    """(version, name, sql) for every migration shipped in factory/store/migrations, sorted."""
    out = []
    for entry in resources.files("factory.store").joinpath("migrations").iterdir():
        m = _MIGRATION_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.name, entry.read_text(encoding="utf-8")))
    out.sort()
    versions = [v for v, _, _ in out]
    if len(versions) != len(set(versions)):
        raise RuntimeError(f"duplicate migration numbers: {versions}")
    return out


class Database:
    """One connection per process (thread-safe via a lock). Use `tx()` for writes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._reading = False  # inside `snapshot()`
        self.conn = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()  # also switches a new database to WAL, under the same file lock

    def migrate(self) -> list[int]:
        """Apply pending migrations. Safe for concurrent openers (file lock + transactional apply)."""
        applied: list[int] = []
        lock_path = self.path.with_name(self.path.name + ".migrate.lock")
        with open(lock_path, "a+") as lock_file, self._lock:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                # Switching to WAL needs an exclusive lock. Two openers switching at once can deadlock, and
                # SQLite then fails one with SQLITE_BUSY *without* calling the busy handler ("database is
                # locked" at once). So the switch happens only here, under the file lock, and only once: WAL
                # is persistent, later openers see it and skip.
                mode = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode).lower() != "wal":
                    self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY,"
                    " name TEXT NOT NULL,"
                    " applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"
                )
                done = {r[0] for r in self.conn.execute("SELECT version FROM schema_migrations")}
                for version, name, sql in migration_files():
                    if version in done:
                        continue
                    log.info("applying migration %s", name)
                    self.conn.execute("BEGIN IMMEDIATE")
                    try:
                        for stmt in _split(sql):
                            self.conn.execute(stmt)
                        self.conn.execute(
                            "INSERT INTO schema_migrations(version, name) VALUES (?, ?)", (version, name)
                        )
                        self.conn.execute("COMMIT")
                    except Exception:
                        self.conn.execute("ROLLBACK")
                        raise
                    applied.append(version)
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
        return applied

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Write transaction (BEGIN IMMEDIATE). Nested calls join the outer transaction."""
        with self._lock:
            if self._reading:  # joining the read transaction would silently lose the write
                raise RuntimeError("tx() inside snapshot(): a snapshot only reads")
            if self.conn.in_transaction:
                yield self.conn
                return
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """Read transaction: every query inside sees one state of the database. Inside a transaction it
        joins it. `tx()` inside raises. Keep it short (it holds the lock): no git, no other I/O."""
        with self._lock:
            if self.conn.in_transaction:
                yield self.conn
                return
            self.conn.execute("BEGIN")
            self._reading = True
            try:
                yield self.conn
            finally:
                self._reading = False
                self.conn.execute("ROLLBACK")

    def query(self, sql: str, params: tuple[object, ...] | dict[str, object] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self.conn.close()


def _split(sql: str) -> list[str]:
    """Split a migration into statements (no triggers/semicolons in strings in our migrations)."""
    stmts, buf = [], []
    for line in sql.splitlines():
        if line.strip().startswith("--"):
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmt = "\n".join(buf).strip()
            if sqlite3.complete_statement(stmt):
                stmts.append(stmt)
                buf = []
    tail = "\n".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts
