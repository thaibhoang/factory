"""`factory trace report|run|export` (mounted by core as `factory trace …`)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import typer

from factory.config import load_for_cli
from factory.store import Store
from factory.store.trace import TraceRepo
from factory.trace.metrics import BY, report, run_timeline

cli = typer.Typer(help="Cost and trace reports.", no_args_is_help=True)

Since = Annotated[str, typer.Option(help="Only from this UTC ISO time/date on, e.g. 2026-01-31.")]


@contextmanager
def _repo() -> Iterator[TraceRepo]:
    store = Store.open(load_for_cli().db_path)  # honours the global `factory --config`
    try:
        yield TraceRepo(store.db)
    finally:
        store.close()


def _short(data: dict[str, Any], limit: int = 160) -> str:
    s = json.dumps(data, sort_keys=True, default=str)
    return s if len(s) <= limit else s[: limit - 1] + "…"


@cli.command("report")
def report_cmd(
    by: Annotated[str, typer.Option(help=f"Group cost by {'|'.join(BY)}.")] = "role",
    since: Since = "",
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output (stable schema).")] = False,
) -> None:
    """Cost per role/model/feature/task/day plus factory metrics."""
    if by not in BY:
        typer.echo(f"--by must be one of {', '.join(BY)}", err=True)
        raise typer.Exit(2)
    with _repo() as repo:
        doc = report(repo, by, since)
    if as_json:
        typer.echo(json.dumps(doc, indent=2, sort_keys=True))
        return
    typer.echo(f"{by:<24} {'runs':>5} {'cost $':>10} {'in tok':>10} {'out tok':>10} {'cache rd':>10}")
    for r in [*doc["rows"], {**doc["totals"], "key": "TOTAL"}]:
        typer.echo(
            f"{r['key'] or '-'!s:<24} {r['runs']:>5} {r['cost_usd']:>10.4f} {r['input_tokens']:>10}"
            f" {r['output_tokens']:>10} {r['cache_read_tokens']:>10}"
        )
    for k, v in doc["metrics"].items():
        typer.echo(f"{k}: {json.dumps(v, sort_keys=True)}")


@cli.command("run")
def run_cmd(
    run_id: str, as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False
) -> None:
    """Timeline of one run's events and its tool-call summary."""
    with _repo() as repo:
        doc = run_timeline(repo, run_id)
    if doc is None:
        typer.echo(f"no run {run_id}", err=True)
        raise typer.Exit(1)
    if as_json:
        typer.echo(json.dumps(doc, indent=2, sort_keys=True, default=str))
        return
    typer.echo(_short(doc["run"], 400))
    for e in doc["events"]:
        typer.echo(f"{e['ts']}  {e['kind']:<18} {_short(e['data'])}")
    t = doc["tools"]
    if t:
        tools = ", ".join(f"{k}={v}" for k, v in sorted(t["tools"].items(), key=lambda kv: -kv[1]))
        typer.echo(
            f"turns {t['turns']}  tool calls {t['tool_calls']} ({tools})  tool bytes in"
            f" {t['tool_result_bytes']} out {t['tool_input_bytes']}"
        )


@cli.command("export")
def export_cmd(since: Since = "") -> None:
    """Events as JSON lines (stdout)."""
    with _repo() as repo:
        for e in repo.events(since=since):
            typer.echo(json.dumps(e, default=str))
