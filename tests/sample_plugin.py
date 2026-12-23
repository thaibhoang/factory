"""A test plugin (named like the sandbox block) exercising both registration phases and its section."""

from __future__ import annotations

from typing import Any

import typer
from pydantic import BaseModel

from factory.config import FactoryConfig
from factory.hooks import HookRegistry
from factory.models import Event, ExecResult, ExecSpec
from factory.plugins import Plugin
from factory.services import Deps, Services


class SampleConfig(BaseModel):
    kind: str = "local"
    level: int = 1


class EchoSandbox:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps

    def exec(self, spec: ExecSpec) -> ExecResult:
        return ExecResult(cmd=list(spec.argv or ()), exit_code=0, stdout="echo")


SEEN: list[Event] = []


def provide(reg: HookRegistry, cfg: FactoryConfig) -> None:
    reg.provide("sandbox", "echo", lambda c, d: EchoSandbox(d))


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    assert isinstance(cfg.section("sandbox"), SampleConfig)
    reg.add_on_event(SEEN.append)


def _hello() -> None:
    typer.echo("hello from sample")


cli = typer.Typer()
cli.command("hello")(_hello)

PLUGIN = Plugin(name="sandbox", register=register, provide=provide, config_model=SampleConfig, cli=cli)

__all__: list[Any] = ["PLUGIN"]
