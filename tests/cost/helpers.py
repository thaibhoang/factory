"""Builders for cost/trace tests: services with the plugins loaded over fakes."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from factory.models import Usage
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeTurn
from factory.services import Services
from tests.fakes import FakeClock, FakeRunner, make_config, make_services
from tests.helpers import ho

PLUGINS = ["factory.cost", "factory.trace"]


def build(
    tmp_path: Path,
    *,
    cost: dict[str, Any] | None = None,
    start: datetime | None = None,
    runner: Any = None,
    **user: Any,
) -> tuple[Orchestrator, Services, FakeRunner]:
    cfg = make_config(tmp_path, plugins=PLUGINS, cost=cost or {}, **user)
    fake = FakeRunner()
    clock = FakeClock(start) if start else FakeClock()
    s = make_services(tmp_path, cfg, runner=runner or fake, clock=clock)
    return Orchestrator(cfg, s), s, fake


def turn(subject: str, role: str, to: str, status: str, usd: float = 0.0, **usage: int) -> FakeTurn:
    return FakeTurn(text=ho(subject, role, to, status), usage=Usage(cost_usd=usd, **usage))


def kinds(s: Services, kind: str) -> list[dict[str, Any]]:
    return [e.data for e in s.store.events.list(kind=kind)]
