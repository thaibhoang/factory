"""`factory evals run|compare|list`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml

from factory.config import ConfigError, FactoryConfig, load_config, resolve_path
from factory.evals.compare import compare
from factory.evals.golden import FAKE_SOLUTIONS, SOLUTION_RE, GoldenError, load_suite
from factory.plugins import PluginError
from factory.store import Store
from factory.store.learning import EvalRepo

cli = typer.Typer(help="Golden-task evals: run a suite on a variant, compare variants.", no_args_is_help=True)

DEFAULT_GOLDEN = Path(__file__).resolve().parents[3] / "golden"


def _main_config_path(ctx: typer.Context) -> Path:
    return resolve_path(ctx.find_root().params.get("config"))


def _load(path: Path) -> FactoryConfig:
    try:
        return load_config(path)
    except (ConfigError, PluginError) as e:
        typer.echo(f"config error: {e}", err=True)
        raise typer.Exit(2) from e


def _raw(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        typer.echo(f"config error: {path}: top level must be a mapping", err=True)
        raise typer.Exit(2)
    return data


def _golden_dir(cfg: FactoryConfig, cfg_path: Path, given: Path | None) -> Path:
    if given is not None:
        return given
    sec = cfg.section("evals")
    gd = getattr(sec, "golden_dir", None)
    if gd is None:
        return DEFAULT_GOLDEN
    return gd if gd.is_absolute() else cfg_path.resolve().parent / gd


@cli.command("run")
def run_cmd(
    ctx: typer.Context,
    suite: Annotated[str, typer.Option(help="Suite name under the golden dir.")],
    variant: Annotated[str, typer.Option(help="Free label for this variant.")],
    config: Annotated[
        Path | None, typer.Option("--config", help="Variant config (default: the main config).")
    ] = None,
    fake: Annotated[
        bool, typer.Option(help="Scripted FakeRunner solutions instead of the configured runner.")
    ] = False,
    solution: Annotated[
        str, typer.Option(help="Scripted solution for --fake: fake/<name> (good, bad, cheat, …).")
    ] = "good",
    task: Annotated[list[str] | None, typer.Option(help="Only these task ids (repeatable).")] = None,
    golden: Annotated[Path | None, typer.Option(help="Golden dir (default: evals.golden_dir).")] = None,
) -> None:
    """Run every task of a suite through the factory; record results under the variant label.
    Exit 0 when every task passed, 1 otherwise, 2 on usage or config errors."""
    from factory.evals.harness import Harness
    from factory.system import SubprocessProc, SystemClock

    main_path = _main_config_path(ctx)
    cfg = _load(main_path)
    if not SOLUTION_RE.match(solution):
        typer.echo(f"--solution must be {', '.join(FAKE_SOLUTIONS)} or another fake/<name> dir", err=True)
        raise typer.Exit(2)
    variant_path = config or main_path
    _load(variant_path)  # fail early on an invalid variant config
    try:
        tasks = load_suite(_golden_dir(cfg, main_path, golden) / suite)
    except GoldenError as e:
        typer.echo(f"golden error: {e}", err=True)
        raise typer.Exit(2) from e
    if task:
        unknown = set(task) - {t.id for t in tasks}
        if unknown:
            typer.echo(f"unknown task(s): {', '.join(sorted(unknown))}", err=True)
            raise typer.Exit(2)
        tasks = [t for t in tasks if t.id in task]
    sec = cfg.section("evals")
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    try:
        try:
            h = Harness(
                _raw(variant_path),
                variant_path.resolve().parent,
                EvalRepo(store.db),
                cfg.state_dir / "evals",
                clock=SystemClock(),
                proc=SubprocessProc(),
                max_steps=getattr(sec, "max_steps", 60),
                hidden_timeout_s=getattr(sec, "hidden_timeout_s", 600.0),
            )
        except ConfigError as e:  # the variant config cannot run isolated
            typer.echo(f"config error: {e}", err=True)
            raise typer.Exit(2) from e
        run_id, results = h.run_suite(suite, tasks, variant, fake=solution if fake else None)
    finally:
        store.close()
    for r in results:
        typer.echo(
            f"{'PASS' if r.passed else 'FAIL'} {r.task_id}: {r.outcome} ${r.cost_usd:.2f} rounds={r.rounds}"
            f" wall={r.wall_s:.1f}s"
        )
        for f in r.failures:
            typer.echo("    " + f.splitlines()[0])
    passed = sum(r.passed for r in results)
    typer.echo(json.dumps({"run_id": run_id, "variant": variant, "passed": passed, "tasks": len(results)}))
    if passed < len(results):  # recorded either way; a cron/CI smoke check sees the failure
        raise typer.Exit(1)


@cli.command("compare")
def compare_cmd(
    ctx: typer.Context,
    a: Annotated[str, typer.Argument(help="Baseline variant label (latest finished run).")],
    b: Annotated[str, typer.Argument(help="Candidate variant label (latest finished run).")],
    as_json: Annotated[bool, typer.Option("--json", help="JSON instead of markdown.")] = False,
    force: Annotated[bool, typer.Option(help="Compare even if suite or fake mode differ.")] = False,
) -> None:
    """Compare the latest runs of two variants. Exit 1 when B regresses, 2 when the runs don't match."""
    cfg = _load(_main_config_path(ctx))
    store = Store.open(cfg.db_path)
    try:
        repo = EvalRepo(store.db)
        runs = {label: repo.latest_run(label) for label in (a, b)}
        missing = [label for label, r in runs.items() if r is None]
        if missing:
            typer.echo(f"no finished eval run for: {', '.join(missing)}", err=True)
            raise typer.Exit(2)
        ra, rb = runs[a], runs[b]
        assert ra is not None and rb is not None
        for label, r in ((a, ra), (b, rb)):
            typer.echo(
                f"{label}: run {r.id} suite={r.suite} fake={r.fake or 'no'} {r.config_hash[:8]}+{r.git_sha}",
                err=as_json,
            )
        if (ra.suite != rb.suite or (ra.fake is None) != (rb.fake is None)) and not force:
            typer.echo("runs differ in suite or fake/real mode (use --force to compare anyway)", err=True)
            raise typer.Exit(2)
        cmp = compare(repo.results(ra.id), repo.results(rb.id), a, b)
    finally:
        store.close()
    typer.echo(cmp.to_json() if as_json else cmp.to_markdown())
    if cmp.regressions:
        raise typer.Exit(1)


@cli.command("list")
def list_cmd(ctx: typer.Context) -> None:
    """Eval runs, oldest first."""
    cfg = _load(_main_config_path(ctx))
    store = Store.open(cfg.db_path)
    try:
        repo = EvalRepo(store.db)
        for r in repo.runs():
            res = repo.results(r.id)
            cost = sum(x.cost_usd for x in res)
            typer.echo(
                f"{r.id} {r.label} {r.config_hash[:8]}+{r.git_sha[:8]} suite={r.suite}"
                f"{' fake=' + r.fake if r.fake else ''} pass={sum(x.passed for x in res)}/{len(res)}"
                f" cost=${cost:.2f} {'done' if r.finished_at else 'unfinished'}"
            )
    finally:
        store.close()
