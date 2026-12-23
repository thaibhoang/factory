"""Queue block (`factory.queue`): durable SQLite job queue, durable worker, worktrees, fan-out, merge queue.

Config: `queue: {kind: sqlite, …}` selects the queue; `worker: {kind: durable}` selects the worker.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from factory.models import FEATURE_RE, TASK_RE
from factory.plugins import Plugin
from factory.ports import Proc
from factory.queue.cli import app
from factory.queue.sqlite import QueueConfig, SqliteQueue, TaskHeads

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


def make_task_heads(cfg: FactoryConfig, proc: Proc, root: Path) -> TaskHeads:
    """`SqliteQueue.task_heads` over the Proc port: one `git for-each-ref` for every task branch of the
    feature, plus `git --no-optional-locks status` (never takes index.lock) per worktree to check."""

    def task_heads(project: str, feature: str, check: set[str]) -> dict[str, str | None]:
        m = FEATURE_RE.match(feature)
        assert m is not None
        dirty = set()
        for task in sorted(check):  # BEFORE the refs: a commit landing in between moves the ref (mismatch)
            wt = root / project / task
            if not (wt / ".git").exists():
                continue  # removed after its merge: nothing uncommitted can be there
            st = proc.run(["git", "--no-optional-locks", "status", "--porcelain"], cwd=wt, timeout_s=60)
            if st.exit_code != 0 or st.stdout.strip():
                dirty.add(task)  # new work not committed (or unreadable): no record covers it
        r = proc.run(
            ["git", "for-each-ref", "--format=%(refname) %(objectname)", f"refs/heads/ctx/T-{m.group(1)}-*"],
            cwd=cfg.project(project).repo_path,
            timeout_s=60,
        )
        if r.exit_code != 0:
            raise RuntimeError(f"git for-each-ref: {r.stderr.strip()[:300]}")
        heads: dict[str, str | None] = {}
        for line in r.stdout.splitlines():
            ref, _, sha = line.partition(" ")
            task = ref.rsplit("/", 1)[-1]
            if TASK_RE.match(task) and sha:
                heads[task] = None if task in dirty else sha
        return heads

    return task_heads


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

    s.queue.task_meta = task_meta
    s.queue.task_heads = make_task_heads(cfg, s.proc, root)


PLUGIN = Plugin(name="queue", config_model=QueueConfig, cli=app, provide=_provide, register=_register)

__all__ = ["PLUGIN", "QueueConfig", "SqliteQueue"]
