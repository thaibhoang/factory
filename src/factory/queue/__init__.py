"""Queue block (`factory.queue`): durable SQLite job queue, durable worker, worktrees, fan-out, merge queue.

Config: `queue: {kind: sqlite, …}` selects the queue; `worker: {kind: durable}` selects the worker.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from factory.plugins import Plugin
from factory.queue.cli import app
from factory.queue.sqlite import QueueConfig, SqliteQueue

if TYPE_CHECKING:
    from factory.config import FactoryConfig
    from factory.hooks import HookRegistry
    from factory.services import Deps


def section(cfg: FactoryConfig) -> QueueConfig:
    s = cfg.section("queue")
    return s if isinstance(s, QueueConfig) else QueueConfig()


def _queue(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.store.queue import QueueRepo

    return SqliteQueue(QueueRepo(d.store.db), d.clock, section(cfg), events=d.events)


def _worker(cfg: FactoryConfig, d: Deps) -> Any:
    from factory.queue.worker import DurableWorker

    qc = section(cfg)
    return DurableWorker(qc, qc.worktrees_dir or cfg.state_dir / "wt")


def _provide(reg: HookRegistry, cfg: FactoryConfig) -> None:
    reg.provide("queue", "sqlite", _queue)
    reg.provide("worker", "durable", _worker)


PLUGIN = Plugin(name="queue", config_model=QueueConfig, cli=app, provide=_provide)

__all__ = ["PLUGIN", "QueueConfig", "SqliteQueue"]
