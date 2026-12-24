from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from factory import config as config_module
from factory.config import FactoryConfig
from factory.orchestrator import Orchestrator
from factory.services import Services
from tests.fakes import make_config, make_services

# Tests also run where factory is not installed (its own verify gate): child processes need src/ too.
_SRC = str(Path(__file__).resolve().parents[1] / "src")
os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (_SRC, os.environ.get("PYTHONPATH")) if p)


@pytest.fixture(autouse=True)
def _no_leaked_cli_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CLI test's `--config` is a process global: undo it, or later tests read that test's config."""
    monkeypatch.setattr(config_module, "_cli_path", None)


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
