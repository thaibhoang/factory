from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from factory.config import FactoryConfig
from factory.orchestrator import Orchestrator
from factory.services import Services
from tests.fakes import make_config, make_services


@pytest.fixture
def cfg(tmp_path: Path) -> FactoryConfig:
    return make_config(tmp_path)


@pytest.fixture
def services(tmp_path: Path, cfg: FactoryConfig) -> Iterator[Services]:
    s = make_services(tmp_path, cfg)
    yield s
    s.store.close()


@pytest.fixture
def orch(cfg: FactoryConfig, services: Services) -> Orchestrator:
    return Orchestrator(cfg, services)
