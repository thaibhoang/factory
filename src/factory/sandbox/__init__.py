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
    from factory.hooks import HookRegistry, StageCtx
    from factory.models import RunPlan
    from factory.services import Deps, Services


def section(cfg: FactoryConfig) -> SandboxConfig:
    s = cfg.section("sandbox")
    return s if isinstance(s, SandboxConfig) else SandboxConfig()


def _docker(cfg: FactoryConfig, d: Deps) -> Any:
    # the state dir (db, transcripts) is never mounted, but for verify's build cache and rebuilt deps
    # (VerifyState: <state_dir>/verify/cache, …/deps), which verify mounts at their host paths
    shared = tuple(str(cfg.state_dir / "verify" / sub) for sub in ("cache", "deps"))
    return DockerSandbox(d.proc, section(cfg), extra_deny=(str(cfg.state_dir),), extra_allow=shared)


def _provide(reg: HookRegistry, cfg: FactoryConfig) -> None:
    reg.provide("sandbox", "docker", _docker)


def _register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    sandbox = services.sandbox
    if not isinstance(sandbox, DockerSandbox):
        return

    def docker_answers(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        sandbox.check()  # before the agent is paid for work that nothing can check
        return plan

    reg.add_plan_run(docker_answers)


PLUGIN = Plugin(name="sandbox", config_model=SandboxConfig, cli=app, provide=_provide, register=_register)

__all__ = ["PLUGIN", "DockerSandbox", "SandboxConfig"]
