"""`factory verify run|install-hooks`."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Annotated

import typer

from factory.ids import new_id
from factory.system import LocalSandbox, SubprocessProc
from factory.verify import changeset
from factory.verify.anticheat import load_protected
from factory.verify.gate import PROTECTED_FILE, VerifyConfig, dangerous, verify_worktree
from factory.verify.install import install_hooks
from factory.verify.pins import VerifyState
from factory.verify.profile import Profile, detect_profile, load_profile

ProfileOpt = Annotated[
    str | None, typer.Option("--profile", help="finamate|go|python|python-ts|rails|ts (default: detect)")
]
ProtectOpt = Annotated[list[str] | None, typer.Option("--protect", help="Extra protected glob.")]
cli = typer.Typer(help="Deterministic verify gate and anti-cheat.", no_args_is_help=True)


def _profile(worktree: Path, name: str | None) -> Profile:
    name = name or detect_profile(worktree)
    if not name:
        typer.echo(
            "cannot detect the stack: pass --profile (finamate, go, python, python-ts, rails, ts)", err=True
        )
        raise typer.Exit(2)
    try:
        return load_profile(name)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e


@cli.command("run")
def run_cmd(
    worktree: Annotated[Path, typer.Argument(help="Worktree to check.")],
    base: Annotated[str, typer.Option("--base", help="Base commit (ref or sha) to compare against.")],
    profile: ProfileOpt = None,
    protect: ProtectOpt = None,
    state: Annotated[Path, typer.Option(help="State dir (logs, stored copies, rebuilt deps).")] = Path(
        "state"
    ),
    network: Annotated[str, typer.Option(help="Sandbox network: none|default.")] = "none",
) -> None:
    """Run anti-cheat + verify of WORKTREE against the commit BASE; print the failure digest.
    Exit 0 when passed, 1 when not, 2 on usage errors."""
    worktree = worktree.resolve()
    prof = _profile(worktree, profile)
    proc = SubprocessProc()
    sha = changeset.resolve(proc, worktree, base)
    if sha is None:
        typer.echo(f"cannot resolve base {base!r} in {worktree}", err=True)
        raise typer.Exit(2)
    st = VerifyState(state.resolve())
    try:
        manifest = changeset.pin_commit(proc, worktree, sha, st.store, dangerous(prof))
        g = verify_worktree(
            sandbox=LocalSandbox(proc),
            worktree=worktree,
            base=manifest,
            store=st.store,
            profile=prof,
            vcfg=VerifyConfig(network="default" if network == "default" else "none"),
            log_dir=st.root / "runs" / new_id("V"),
            protected=list(protect or []),
            deps_root=st.deps,
            cache_root=st.cache / prof.name,
        )
    except changeset.ChangeSetError as e:
        typer.echo(f"git error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(g.digest)
    raise typer.Exit(0 if g.outcome.passed else 1)


@cli.command("install-hooks")
def install_cmd(
    worktree: Annotated[Path, typer.Argument(help="Worktree to install the Claude Code hooks into.")],
    profile: ProfileOpt = None,
    protect: ProtectOpt = None,
) -> None:
    """Merge the factory hooks into <worktree>/.claude/settings.local.json (idempotent)."""
    worktree = worktree.resolve()
    prof = _profile(worktree, profile)
    pf = worktree / PROTECTED_FILE
    globs = [*(protect or []), *(load_protected(pf.read_text(encoding="utf-8")) if pf.is_file() else [])]
    typer.echo(f"hooks installed: {install_hooks(worktree, prof, globs)}")


@cli.command("accept-protected")
def accept_protected_cmd(
    subject: Annotated[str, typer.Argument(help="Subject (task or feature id) whose pin to change.")],
    paths: Annotated[list[str], typer.Argument(help="Protected file(s), relative to the worktree.")],
    project: Annotated[str | None, typer.Option(help="Project (default: the only one).")] = None,
    by: Annotated[str, typer.Option(help="Who accepts (recorded in the event).")] = "human",
) -> None:
    """Human only: make the current content of protected file(s) the pristine copy verify enforces
    (a deleted file stops being protected). Emits `verify.protected_accepted`."""
    from factory.config import load_for_cli
    from factory.models import Event
    from factory.store import Store
    from factory.system import SystemClock
    from factory.verify.pins import Pin

    cfg = load_for_cli()
    names = [project] if project else list(cfg.projects)
    if len(names) != 1 or names[0] not in cfg.projects:
        typer.echo("pass --project (one of: " + ", ".join(cfg.projects) + ")", err=True)
        raise typer.Exit(2)
    st = VerifyState(cfg.state_dir)
    pin = st.pin(names[0], subject)
    if pin is None:
        typer.echo(f"no verify pin for {names[0]}/{subject}", err=True)
        raise typer.Exit(2)
    protected, changes = dict(pin.protected), dict[str, str | None]()
    for rel in paths:
        f = Path(pin.worktree) / rel
        if f.is_file() and not f.is_symlink():
            data = f.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            st.store.put(digest, data)
            protected[rel], changes[rel] = digest, digest
        else:
            protected.pop(rel, None)
            changes[rel] = None
    st.set_pin(names[0], subject, Pin(pin.manifest, pin.base_sha, pin.worktree, pin.created, protected))
    now = SystemClock().now()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(cfg.db_path)
    try:
        store.events.insert(
            Event(
                id=new_id("E", now),
                ts=now,
                kind="verify.protected_accepted",
                project=names[0],
                subject=subject,
                role="human",
                data={"by": by, "files": changes},
            )
        )
    finally:
        store.close()
    for rel, d in changes.items():
        typer.echo(f"{rel}: {'accepted ' + d[:12] if d else 'no longer protected'}")
