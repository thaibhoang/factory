"""`factory sandbox build-images [--stack S]` and `factory sandbox doctor`."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from factory.ports import Proc
from factory.sandbox.docker import SandboxConfig

app = typer.Typer(help="Docker sandbox: build stack images, check the daemon.", no_args_is_help=True)

REPO_DOCKER_DIR = Path(__file__).resolve().parents[3] / "docker"


def dockerfiles_dir(cfg: SandboxConfig) -> Path:
    return cfg.dockerfiles_dir or REPO_DOCKER_DIR


def stacks(cfg: SandboxConfig) -> list[str]:
    d = dockerfiles_dir(cfg)
    return sorted(p.parent.name for p in d.glob("*/Dockerfile")) if d.is_dir() else []


def image_of(cfg: SandboxConfig, stack: str) -> str:
    return cfg.images.get(stack, f"{cfg.image_prefix}{stack}:latest")


def build_argv(cfg: SandboxConfig, stack: str) -> list[str]:
    ctx = dockerfiles_dir(cfg) / stack
    return [cfg.binary, "build", "-t", image_of(cfg, stack), *cfg.build_args, str(ctx)]


def doctor_checks(cfg: SandboxConfig, proc: Proc) -> list[tuple[str, bool, str]]:
    """(name, ok, detail) for the daemon and every stack image."""
    cwd = Path.cwd()
    r = proc.run([cfg.binary, "version", "--format", "{{.Server.Version}}"], cwd=cwd, timeout_s=20)
    lines = (r.stdout or r.stderr).strip().splitlines()
    checks = [("docker daemon", r.exit_code == 0, lines[-1][:200] if lines else "")]
    if r.exit_code != 0:
        return checks
    for stack in stacks(cfg):
        img = image_of(cfg, stack)
        ri = proc.run([cfg.binary, "image", "inspect", "--format", "{{.Id}}", img], cwd=cwd, timeout_s=20)
        checks.append((f"image {stack}", ri.exit_code == 0, img if ri.exit_code == 0 else f"{img} missing"))
    return checks


def _section() -> SandboxConfig:
    from factory.config import load_for_cli
    from factory.sandbox import section

    return section(load_for_cli())


@app.command("build-images")
def build_images(stack: Annotated[str | None, typer.Option(help="Only this stack.")] = None) -> None:
    """Build `docker/<stack>/Dockerfile` images (all stacks by default)."""
    from factory.system import SubprocessProc

    cfg = _section()
    todo = [stack] if stack else stacks(cfg)
    if stack and stack not in stacks(cfg):
        typer.echo(f"unknown stack {stack!r} (known: {', '.join(stacks(cfg))})", err=True)
        raise typer.Exit(2)
    failed = False
    for s in todo:
        r = SubprocessProc().run(build_argv(cfg, s), cwd=Path.cwd(), timeout_s=3600)
        ok = r.exit_code == 0
        failed |= not ok
        typer.echo(f"[{'ok' if ok else 'FAIL'}] {image_of(cfg, s)}")
        if not ok:
            typer.echo("\n".join((r.stdout + r.stderr).strip().splitlines()[-20:]), err=True)
    if failed:
        raise typer.Exit(1)


@app.command()
def doctor() -> None:
    """Docker reachable and stack images present."""
    from factory.system import SubprocessProc

    checks = doctor_checks(_section(), SubprocessProc())
    for name, ok, detail in checks:
        typer.echo(f"[{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
    if not all(ok for _, ok, _ in checks):
        raise typer.Exit(1)


@app.command()
def reap() -> None:
    """Kill sandbox containers left behind by dead worker processes on this host."""
    from factory.sandbox.docker import DockerSandbox
    from factory.system import SubprocessProc

    killed = DockerSandbox(SubprocessProc(), _section()).reap_orphans()
    typer.echo(f"killed {len(killed)} orphaned sandbox containers")
