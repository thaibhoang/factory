"""Store (acc. 7): migrations idempotent, WAL on, concurrent open from two processes."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from pathlib import Path

from factory.models import Event
from factory.store import Store
from factory.store.db import _split, migration_files
from tests.fakes import T0


def test_migrations_idempotent_and_wal(tmp_path: Path) -> None:
    db = tmp_path / "f.db"
    s = Store.open(db)
    versions = [v for v, _, _ in migration_files()]
    assert [r[0] for r in s.db.query("SELECT version FROM schema_migrations ORDER BY version")] == versions
    assert s.db.query("PRAGMA journal_mode")[0][0] == "wal"
    assert int(s.db.query("PRAGMA busy_timeout")[0][0]) >= 5000
    assert s.db.migrate() == []
    s.close()
    s2 = Store.open(db)
    assert len(s2.db.query("SELECT * FROM schema_migrations")) == len(versions)
    s2.close()


def test_migration_numbers_are_in_core_range() -> None:
    assert all(1 <= v <= 9 for v, name, _ in migration_files() if name.startswith("00"))


def test_split_handles_triggers() -> None:
    sql = "CREATE TABLE a(x);\n-- c\nCREATE TRIGGER t AFTER INSERT ON a BEGIN\n  SELECT 1;\nEND;\n"
    assert len(_split(sql)) == 2


def test_tx_rolls_back(tmp_path: Path) -> None:
    s = Store.open(tmp_path / "f.db")
    e = Event(id="E1", ts=T0, kind="k", project="p")
    try:
        with s.db.tx():
            s.events.insert(e)
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert s.events.list() == []
    s.events.insert(e)
    assert [x.id for x in s.events.list(kind="k")] == ["E1"]


CHILD = textwrap.dedent("""
    import sys, time
    from datetime import datetime, timezone
    from pathlib import Path
    from factory.models import Event
    from factory.store import Store
    start = float(sys.argv[3])
    while time.time() < start:  # barrier: every process opens the new database at the same instant
        pass
    s = Store.open(Path(sys.argv[1]))
    for i in range(50):
        s.events.insert(Event(id=f"{sys.argv[2]}-{i}", ts=datetime.now(timezone.utc), kind="x", project="p"))
    s.close()
""")


def test_concurrent_open_two_processes(tmp_path: Path) -> None:
    """Simultaneous first opens of a new database (the WAL switch + migrations race, see Database.migrate)."""
    db = tmp_path / "shared.db"
    start = str(time.time() + 0.6)  # after the interpreters have started
    names = ("a", "b", "c", "d")
    procs = [
        subprocess.Popen([sys.executable, "-c", CHILD, str(db), n, start], stderr=subprocess.PIPE, text=True)
        for n in names
    ]
    for p in procs:
        _, err = p.communicate(timeout=30)
        assert p.returncode == 0, err
    s = Store.open(db)
    assert len(s.events.list(kind="x")) == 50 * len(names)
    assert s.db.query("PRAGMA journal_mode")[0][0] == "wal"
    assert len(s.db.query("SELECT * FROM schema_migrations")) == len(migration_files())
    s.close()
