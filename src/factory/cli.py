"""`factory` command line. Plugin CLIs (Plugin.cli) are mounted under their names."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from importlib import resources
from pathlib import Path
from typing import Annotated

import typer

from factory.config import (
    CONFIG_ENV,
    ConfigError,
    FactoryConfig,
    load_config,
    load_for_cli,
    resolve_path,
    set_cli_config_path,
)
from factory.ids import new_id
from factory.models import Job
from factory.plugins import PluginError

app = typer.Typer(
    help="Self-hosted multi-agent software factory.", no_args_is_help=True, pretty_exceptions_enable=False
)
_state: dict[str, str | None] = {"config": None}


@app.callback()
def _main(
    config: Annotated[
        str | None, typer.Option("--config", "-c", help=f"Config file (or ${CONFIG_ENV}).")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    _state["config"] = config
    set_cli_config_path(config)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _cfg() -> FactoryConfig:
    """Kept for blocks that patch `cli._state` (compat until they use factory.config.load_for_cli)."""
    return load_for_cli(_state["config"])


def example_config_text() -> str:
    packaged = resources.files("factory").joinpath("factory.example.yaml")
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")
    return (Path(__file__).resolve().parents[2] / "factory.example.yaml").read_text(encoding="utf-8")


@app.command()
def init(force: Annotated[bool, typer.Option(help="Overwrite an existing config.")] = False) -> None:
    """Write factory.yaml from the example and create the state dir."""
    path = resolve_path(_state["config"])
    if path.exists() and not force:
        typer.echo(f"{path} exists (use --force to overwrite)")
    else:
        path.write_text(example_config_text(), encoding="utf-8")
        typer.echo(f"wrote {path}")
    cfg = _cfg()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    typer.echo(f"state dir {cfg.state_dir}")


@app.command("run-stage")
def run_stage(
    project: Annotated[str, typer.Option()],
    role: Annotated[str, typer.Option()],
    subject: Annotated[str, typer.Option()],
    worktree: Annotated[Path | None, typer.Option()] = None,
    instructions: Annotated[str | None, typer.Option(help="Extra instructions for the agent.")] = None,
) -> None:
    """Run one stage synchronously (debugging). Prints the StageResult as JSON."""
    from factory.orchestrator import Orchestrator
    from factory.services import build_services

    cfg = _cfg()
    services = build_services(cfg)
    payload: dict[str, object] = {}
    if worktree:
        payload["worktree"] = str(worktree.resolve())
    if instructions:
        payload["instructions"] = instructions
    job = Job(id=new_id("J"), project=project, subject=subject, role=role, payload=payload, attempts=1)
    try:
        res = Orchestrator(cfg, services).run_stage(job)
    except ConfigError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(res.model_dump_json(indent=2))


@app.command()
def worker(once: Annotated[bool, typer.Option(help="Run at most one job, then exit.")] = False) -> None:
    """Lease and run stage jobs from the configured queue (with the configured `worker` provider)."""
    from factory.orchestrator import Orchestrator
    from factory.services import build_services

    cfg = _cfg()
    services = build_services(cfg)
    n = services.worker.work(Orchestrator(cfg, services), once=once)
    typer.echo(json.dumps({"jobs": n}))


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def report(ctx: typer.Context) -> None:
    """Usage/cost report: delegates to `factory trace report …` (needs the trace plugin)."""
    cfg = _cfg()
    trace = next((p for p in cfg.loaded_plugins if p.name == "trace"), None)
    if trace is None or trace.cli is None:
        typer.echo(
            "factory report needs the trace plugin: add factory.trace to `plugins:` in the config", err=True
        )
        raise typer.Exit(2)
    cmd = typer.main.get_command(trace.cli)
    rv = cmd.main(args=["report", *ctx.args], prog_name="factory report", standalone_mode=False)
    if isinstance(rv, int) and rv:  # standalone_mode=False returns typer.Exit codes instead of exiting
        raise typer.Exit(rv)


@app.command()
def doctor() -> None:
    """Check config, claude and git on PATH, and the state dir. Prints no secrets."""
    ok = True

    def report(name: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and good
        typer.echo(f"[{'ok' if good else 'FAIL'}] {name}{': ' + detail if detail else ''}")

    try:
        cfg = load_config(_state["config"])
        report(
            "config", True, f"{resolve_path(_state['config'])} (plugins: {', '.join(cfg.plugins) or 'none'})"
        )
    except (ConfigError, PluginError) as e:
        report("config", False, str(e).splitlines()[0])
        raise typer.Exit(1) from e
    if cfg.runner.kind == "claude_code":
        found = shutil.which(cfg.runner.binary)
        report("claude", found is not None, found or f"{cfg.runner.binary} not on PATH")
    git = shutil.which("git")
    report("git", git is not None, git or "not on PATH")
    if git is not None:  # the identity of the factory's own commits (task/feature commits, merges)
        name, email = cfg.git.author_name, cfg.git.author_email
        r = subprocess.run(
            [git, "-c", f"user.name={name}", "-c", f"user.email={email}", "var", "GIT_COMMITTER_IDENT"],
            capture_output=True,
            text=True,
            check=False,
        )
        report("git identity", r.returncode == 0 and "@" in email, f"{name} <{email}> (config `git:`)")
    if os.geteuid() == 0:  # root-owned worktrees map to nobody in the docker sandbox: every check fails
        typer.echo("[warn] running as root: run the factory as its own user (docs/OPERATIONS.md)")
    if cfg.provider_name("sandbox", "local") == "docker":
        typer.echo("[info] sandbox docker: check daemon and images with `factory sandbox doctor`")
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cfg.state_dir):
            pass
        from factory.store import Store

        Store.open(cfg.db_path).close()
        report("state dir", True, str(cfg.state_dir))
    except Exception as e:  # any failure here is a finding, not a crash
        report("state dir", False, f"{cfg.state_dir}: {type(e).__name__}")
    for (
        name,
        p,
    ) in cfg.projects.items():  # a missing repo is a warning: the example config names a placeholder
        status = "ok" if p.repo_path.is_dir() else "warn"
        typer.echo(f"[{status}] project {name}: {p.repo_path}")
    if not ok:
        raise typer.Exit(1)


def _mount_plugins(argv: list[str]) -> None:
    """Mount plugin CLIs before typer parses argv. Config errors are reported by the commands."""
    config = None
    for i, a in enumerate(argv):
        if a in ("--config", "-c") and i + 1 < len(argv):
            config = argv[i + 1]
        elif a.startswith("--config="):
            config = a.split("=", 1)[1]
    if not resolve_path(config).is_file():
        return
    try:
        cfg = load_config(config)
    except (ConfigError, PluginError):
        return
    for p in cfg.loaded_plugins:
        if p.cli is not None:
            app.add_typer(p.cli, name=p.name)


def main() -> None:
    _mount_plugins(sys.argv[1:])
    app()


if __name__ == "__main__":
    main()
