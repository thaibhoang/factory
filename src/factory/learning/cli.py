"""`factory learning mine|list|accept|reject` (mounted under the plugin name)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated

import typer

from factory.config import ConfigError, load_config, resolve_path
from factory.plugins import PluginError

if TYPE_CHECKING:
    from factory.learning.miner import Miner
    from factory.store import Store

cli = typer.Typer(
    help="Learning loop (`factory learning …`): recurring findings → proposals (never auto-applied).",
    no_args_is_help=True,
)


@contextmanager
def _open(ctx: typer.Context) -> Iterator[tuple[Miner, Store]]:
    from factory.learning import make_miner
    from factory.store import Store
    from factory.system import SystemClock

    try:
        cfg = load_config(resolve_path(ctx.find_root().params.get("config")))
    except (ConfigError, PluginError) as e:
        typer.echo(f"config error: {e}", err=True)
        raise typer.Exit(2) from e
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    try:
        yield make_miner(cfg, store, SystemClock()), store
    finally:
        store.close()


@cli.command("mine")
def mine_cmd(ctx: typer.Context) -> None:
    """Backfill findings from the event log and propose every signature over the threshold."""
    from factory.events import HANDOFF_ACCEPTED, HUMAN_ANSWERED

    with _open(ctx) as (miner, store):
        kinds = (HANDOFF_ACCEPTED, HUMAN_ANSWERED)
        new = miner.mine(e for kind in kinds for e in store.events.list(kind=kind))
        for p in new:
            typer.echo(f"{p.id} {p.kind} {p.occurrences}x/{p.subjects} subjects → {p.path}")
        typer.echo(f"{len(new)} new proposal(s)")


@cli.command("note")
def note_cmd(
    ctx: typer.Context,
    project: str,
    subject: str,
    text: str,
    at: Annotated[str, typer.Option(help="path:line it is about")] = "",
) -> None:
    """Record a lesson the factory missed, e.g. a bug found while testing or merging SUBJECT."""
    if not text.strip():
        typer.echo("the note is empty", err=True)
        raise typer.Exit(2)
    with _open(ctx) as (miner, _store):
        new = miner.note(project, subject, text, at)
        typer.echo("noted" + "".join(f"\n{p.id} {p.kind} → {p.path}" for p in new))


@cli.command("list")
def list_cmd(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option(help="new|accepted|rejected")] = None,
) -> None:
    """Proposals, oldest first."""
    with _open(ctx) as (miner, _store):
        for p in miner.repo.proposals(status):
            typer.echo(f"{p.id} [{p.status}] {p.kind} {p.occurrences}x/{p.subjects} subjects: {p.title}")


def _decide(ctx: typer.Context, proposal_id: str, status: str) -> None:
    with _open(ctx) as (miner, _store):
        p = miner.repo.proposal(proposal_id)
        if p is None:
            typer.echo(f"unknown proposal {proposal_id}", err=True)
            raise typer.Exit(2)
        if not miner.repo.decide(proposal_id, status, miner.clock.now()):
            typer.echo(f"{proposal_id} is already {p.status}", err=True)
            raise typer.Exit(1)
        typer.echo(f"{proposal_id} {status}")
        if status == "accepted":
            typer.echo("Apply this patch yourself (nothing was changed):\n" + p.patch)


@cli.command("accept")
def accept_cmd(ctx: typer.Context, proposal_id: str) -> None:
    """Mark a proposal accepted and print its patch (nothing is applied)."""
    _decide(ctx, proposal_id, "accepted")


@cli.command("reject")
def reject_cmd(ctx: typer.Context, proposal_id: str) -> None:
    """Mark a proposal rejected."""
    _decide(ctx, proposal_id, "rejected")
