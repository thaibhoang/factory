"""Queue block (`factory.queue`): durable SQLite job queue, durable worker, worktrees, fan-out, merge queue.

Config: `queue: {kind: sqlite, …}` selects the queue; `worker: {kind: durable}` selects the worker.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from factory.plugins import Plugin
from factory.queue.cli import app
from factory.queue.sqlite import QueueConfig, SqliteQueue

if TYPE_CHECKING:
    from factory.config import FactoryConfig
    from factory.hooks import HookRegistry
    from factory.services import Deps, Services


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


def _register(reg: HookRegistry, s: Services, cfg: FactoryConfig) -> None:
    """Fan-out declarations from the task card (`task_meta`); task heads from the Git port (`task_head`)."""
    if not isinstance(s.queue, SqliteQueue):
        return
    qc = section(cfg)
    root = qc.worktrees_dir or cfg.state_dir / "wt"

    def task_meta(project: str, task: str) -> Mapping[str, Any]:
        from factory.models import feature_of

        ref = cfg.project(project)
        feat_wt = root / project / (feature_of(task) or task)  # where tech wrote the plan (ctxkit cards)
        return s.context.task_meta(ref, feat_wt if (feat_wt / ".git").exists() else ref.repo_path, task)

    def task_head(project: str, task: str) -> str | None:
        """Task branch head, or None when unknown or when the task worktree holds uncommitted work."""
        from factory.queue.worktrees import branch_of
        from factory.system import GitError

        try:
            head = s.git.rev_parse(cfg.project(project).repo_path, branch_of(task))
            wt = root / project / task
            if (wt / ".git").exists() and s.git.changed_files(wt, "HEAD"):
                return None  # new work not committed yet: not the head any record covers
        except (GitError, ValueError):
            return None
        return head

    s.queue.task_meta = task_meta
    s.queue.task_head = task_head


PLUGIN = Plugin(name="queue", config_model=QueueConfig, cli=app, provide=_provide, register=_register)

__all__ = ["PLUGIN", "QueueConfig", "SqliteQueue"]
