from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from factory.config import FactoryConfig
from factory.models import Job, StageResult
from factory.queue.sqlite import QueueConfig, SqliteQueue
from factory.services import Services
from factory.store import Store
from factory.store.queue import QueueRepo
from tests.fakes import FakeClock, make_config, make_services


def qjob(subject: str = "FEAT-001", role: str = "dev", **kw: Any) -> Job:
    return Job(id=kw.pop("id", ""), project=kw.pop("project", "demo"), subject=subject, role=role, **kw)


def make_queue(tmp_path: Path, clock: FakeClock | None = None, **cfg: Any) -> SqliteQueue:
    store = Store.open(tmp_path / "q.db")
    return SqliteQueue(QueueRepo(store.db), clock or FakeClock(), QueueConfig(**cfg), random.Random(7))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def queue(tmp_path: Path, clock: FakeClock) -> SqliteQueue:
    return make_queue(tmp_path, clock)


class StubOrch:
    """What the worker uses of an Orchestrator: `s`, `cfg`, `emit`, `run_stage`."""

    def __init__(self, s: Services, cfg: FactoryConfig, fn: Callable[[Job], StageResult]) -> None:
        self.s, self.cfg, self.fn = s, cfg, fn
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.ran: list[Job] = []

    def run_stage(self, job: Job) -> StageResult:
        self.ran.append(job)
        return self.fn(job)

    def emit(self, kind: str, **kw: Any) -> None:
        self.events.append((kind, kw))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]


def ok_result(job: Job, next_role: str = "gate_code", enqueued: list[str] | None = None) -> StageResult:
    return StageResult(
        run_id="R1", handoff_id="H1", next_role=next_role, status="routed", enqueued=enqueued or []
    )


@pytest.fixture
def qservices(tmp_path: Path) -> Iterator[tuple[FactoryConfig, Services]]:
    cfg = make_config(
        tmp_path,
        plugins=["factory.queue"],
        queue={"kind": "sqlite", "worktrees": False, "heartbeat_s": 0.05, "poll_s": 0.01},
        worker={"kind": "durable"},
    )
    s = make_services(tmp_path, cfg)
    yield cfg, s
    s.store.close()
