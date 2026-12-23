"""`factory verify run|install-hooks`."""

from __future__ import annotations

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

ProfileOpt = Annotated[str | None, typer.Option("--profile", help="go|python|rails|ts (default: detect)")]
ProtectOpt = Annotated[list[str] | None, typer.Option("--protect", help="Extra protected glob.")]
cli = typer.Typer(help="Deterministic verify gate and anti-cheat.", no_args_is_help=True)


def _profile(worktree: Path, name: str | None) -> Profile:
    name = name or detect_profile(worktree)
    if not name:
        typer.echo("cannot detect the stack: pass --profile (go, python, rails, ts)", err=True)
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
    """Merge the factory hooks into <worktree>/.claude/settings.json (idempotent)."""
    worktree = worktree.resolve()
    prof = _profile(worktree, profile)
    pf = worktree / PROTECTED_FILE
    globs = [*(protect or []), *(load_protected(pf.read_text(encoding="utf-8")) if pf.is_file() else [])]
    typer.echo(f"hooks installed: {install_hooks(worktree, prof, globs)}")
