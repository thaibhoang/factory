"""`factory web …`: the server and its password. Imports without FastAPI, which only the server needs."""

from __future__ import annotations

import getpass
import importlib
import ipaddress
import warnings
from typing import Annotated

import typer

from factory.config import load_for_cli
from factory.store import Store
from factory.web.auth import Auth, PasswordError, encode_password

DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 8765

app = typer.Typer(help="Web API: the server and the login password.")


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


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


@app.callback(invoke_without_command=True)
def serve(
    ctx: typer.Context,
    host: Annotated[str, typer.Option(help="Address to listen on.")] = DEFAULT_HOST,
    port: Annotated[int, typer.Option(min=0, max=65535, help="Port to listen on.")] = DEFAULT_PORT,
) -> None:
    """Start the web API (without a command)."""
    if ctx.invoked_subcommand is not None:
        return
    try:
        import uvicorn

        importlib.import_module("fastapi")  # fail here, before anything is opened
    except ImportError:
        raise _fail(
            "the web server needs the extra `web`: `uv sync --extra web` (or `pip install 'factory[web]'`)"
        ) from None
    cfg = load_for_cli()
    if not host.strip():
        raise _fail("--host is empty")  # uvicorn would listen on every address
    if cfg.provider_name("queue", "memory") == "memory":
        raise _fail("needs `queue: {kind: sqlite}`: a memory queue is lost on exit")

    from factory.human import HumanService
    from factory.services import build_services
    from factory.web.app import create_app
    from factory.web.pages import ui_dir

    services = build_services(cfg)
    try:
        auth = Auth(services.store.db)
        if not auth.has_password():
            raise _fail("no password set: run `factory web set-password` first")
        if not _is_loopback(host):
            typer.echo(f"warning: {host} is not a loopback address: passwords travel unencrypted", err=True)
        uvicorn.run(
            create_app(HumanService(cfg, services), auth, host=host, ui=ui_dir()),
            host=host,
            port=port,
            proxy_headers=False,  # or a local program could set X-Forwarded-*
            server_header=False,
            ws="none",
            log_config=None,
        )
    finally:
        services.store.close()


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
