"""Stand-in for the trace block: a plugin named `trace` with a `report` command (for `factory report`)."""

from __future__ import annotations

from typing import Annotated

import typer

from factory.config import load_for_cli
from factory.plugins import Plugin

cli = typer.Typer()


@cli.command("report")
def report(json_out: Annotated[bool, typer.Option("--json")] = False) -> None:
    cfg = load_for_cli()  # the public loader sees the global --config
    typer.echo(f"trace report json={json_out} state={cfg.state_dir.name}")


@cli.command("other")
def other() -> None:
    typer.echo("other")


PLUGIN = Plugin(name="trace", cli=cli)
