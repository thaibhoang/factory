"""`factory web …`. Imports without FastAPI: setting the password needs no extra."""

from __future__ import annotations

import getpass
import warnings

import typer

from factory.config import load_for_cli
from factory.store import Store
from factory.web.auth import Auth, PasswordError, encode_password

app = typer.Typer(help="Web API: the login password.", no_args_is_help=True)


def _fail(message: str) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(2)


def _ask(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # raised before anything is read
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise _fail("cannot hide the input: run this in a terminal") from None
        except EOFError:
            raise _fail("no password entered") from None


@app.command("set-password")
def set_password() -> None:
    """Set the login password (asked twice). Ends every session and lifts a login block."""
    cfg = load_for_cli()
    password = _ask("New password: ")
    try:
        secret = encode_password(password)
        again = _ask("Repeat password: ")
        if encode_password(again) != secret:
            raise _fail("the two passwords differ")
    except PasswordError as e:
        raise _fail(str(e)) from None
    store = Store.open(cfg.db_path)
    try:
        Auth(store.db).set_password(password)
    finally:
        store.close()
    typer.echo("password set")
