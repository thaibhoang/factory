"""Sandbox block (`factory.sandbox`): `DockerSandbox` provider `docker` + `factory sandbox` CLI.

Config: `sandbox: {kind: docker, …}` (see `SandboxConfig`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from factory.plugins import Plugin
from factory.sandbox.cli import app
from factory.sandbox.docker import DockerSandbox, SandboxConfig

if TYPE_CHECKING:
    from factory.config import FactoryConfig
    from factory.hooks import HookRegistry
    from factory.services import Deps


def section(cfg: FactoryConfig) -> SandboxConfig:
    s = cfg.section("sandbox")
    return s if isinstance(s, SandboxConfig) else SandboxConfig()


def _docker(cfg: FactoryConfig, d: Deps) -> Any:
    return DockerSandbox(d.proc, section(cfg), extra_deny=(str(cfg.state_dir),))  # db, transcripts


def _provide(reg: HookRegistry, cfg: FactoryConfig) -> None:
    reg.provide("sandbox", "docker", _docker)


PLUGIN = Plugin(name="sandbox", config_model=SandboxConfig, cli=app, provide=_provide)

__all__ = ["PLUGIN", "DockerSandbox", "SandboxConfig"]
