"""`factory` command line. Plugin CLIs (Plugin.cli) are mounted under their names."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from getpass import getuser
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
import yaml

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
from factory.ports import Outage
from factory.web.cli import app as web_app

if TYPE_CHECKING:
    from factory.human import HumanService

app = typer.Typer(
    help="Self-hosted multi-agent software factory.", no_args_is_help=True, pretty_exceptions_enable=False
)
app.add_typer(web_app, name="web")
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
    except Outage as e:
        typer.echo(f"outage ({e.info.kind}): {e}", err=True)
        raise typer.Exit(3) from e
    typer.echo(res.model_dump_json(indent=2))


def _human() -> HumanService:
    from factory.human import HumanService
    from factory.services import build_services

    cfg = _cfg()
    if cfg.provider_name("queue", "memory") == "memory":
        typer.echo("error: needs `queue: {kind: sqlite}`: a memory queue is lost on exit", err=True)
        raise typer.Exit(2)
    return HumanService(cfg, build_services(cfg))


@contextmanager
def _human_errors() -> Iterator[None]:
    from factory.human import HumanError

    try:
        yield
    except (HumanError, ConfigError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e


def _text(value: str) -> str:
    return sys.stdin.read() if value == "-" else value


def _whoami() -> str:
    try:
        return getuser()
    except (KeyError, OSError):  # a container uid without a passwd entry and no $USER
        return "human"


@app.command()
def submit(
    project: Annotated[str, typer.Argument()],
    request: Annotated[str, typer.Argument(help="What you want built; `-` reads stdin.")],
    priority: Annotated[int, typer.Option(help="Higher runs first.")] = 0,
) -> None:
    """Give the factory a new feature (starts at the ba stage)."""
    svc = _human()
    with _human_errors():
        fid, job = svc.submit(project, _text(request), by=_whoami(), priority=priority)
    typer.echo(f"{fid} queued ({job.id})")


@app.command()
def inbox(
    project: Annotated[str | None, typer.Option()] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Work that waits for you (oldest first)."""
    svc = _human()
    items = svc.inbox(project)
    if as_json:
        typer.echo(json.dumps([r.model_dump(mode="json") for r in items], indent=2))
        return
    if stop := svc.outage():
        at = stop["until"].astimezone().strftime("%Y-%m-%d %H:%M")
        typer.echo(f"PAUSED until {at} ({stop['kind']}): {stop['reason']}")
        typer.echo("        goes on by itself; fixed it already? `factory queue resume`")
    if not items:
        typer.echo("nothing waits for you")
    for r in items:
        ask = "; ".join(r.questions) or r.reason
        head = f"{r.id[-6:]}  {r.project}  {r.subject}  {r.role or '-'}  {r.cause}"
        typer.echo(f"{head}\n        {ask[:300]}")


@app.command()
def show(request: Annotated[str, typer.Argument(help="Request id or its last characters.")]) -> None:
    """Everything about one request: handoff, open findings, cost, earlier answers (YAML)."""
    svc = _human()
    with _human_errors():
        doc = svc.details(request)
    typer.echo(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))


@app.command()
def answer(
    request: Annotated[str, typer.Argument(help="Request id or its last characters.")],
    text: Annotated[str, typer.Argument(help="Your decision; `-` reads stdin.")] = "",
    role: Annotated[str | None, typer.Option(help="Resume at this role instead of the default.")] = None,
    add_budget: Annotated[float | None, typer.Option(help="Extra USD for the budget that ran out.")] = None,
) -> None:
    """Answer a request: the work resumes and every later stage sees the answer."""
    svc = _human()
    with _human_errors():
        job = svc.answer(request, _text(text), by=_whoami(), role=role, add_budget=add_budget)
    typer.echo(f"{job.subject} resumes at {job.role} ({job.id})")


@app.command()
def approve(
    request: Annotated[str, typer.Argument(help="Request id or its last characters.")],
    note: Annotated[str, typer.Argument(help="Optional remark for the later stages; `-` reads stdin.")] = "",
) -> None:
    """Approve a spec: planning starts. To ask for changes instead, use `answer`."""
    svc = _human()
    with _human_errors():
        job = svc.approve(request, _text(note), by=_whoami())
    typer.echo(f"{job.subject} approved, goes on at {job.role} ({job.id})")


@app.command()
def dismiss(
    request: Annotated[str, typer.Argument(help="Request id or its last characters.")],
    note: Annotated[str, typer.Argument()] = "",
) -> None:
    """Close a request without running anything (you solved it by hand, or drop the work)."""
    svc = _human()
    with _human_errors():
        svc.dismiss(request, note, by=_whoami())
    typer.echo("dismissed")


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
