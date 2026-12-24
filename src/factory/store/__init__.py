"""Persistence. All SQL lives in this package (ARCHITECTURE §2)."""

from __future__ import annotations

from pathlib import Path

from factory.store.context import ContextRepo
from factory.store.db import Database
from factory.store.events import EventRepo
from factory.store.human import HumanRepo
from factory.store.runs import RunRepo


class Store:
    """Core repositories over one Database. Blocks build their own repos on `store.db`."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.runs = RunRepo(db)
        self.events = EventRepo(db)
        self.context = ContextRepo(db)
        self.human = HumanRepo(db)

    @classmethod
    def open(cls, path: Path) -> Store:
        return cls(Database(path))

    def close(self) -> None:
        self.db.close()


__all__ = ["Database", "Store"]
