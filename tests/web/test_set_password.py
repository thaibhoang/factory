from __future__ import annotations

import getpass
import subprocess
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from factory.cli import app
from factory.store.db import Database
from factory.web import auth as auth_module
from factory.web.auth import Auth

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "SCRYPT_N", 2**4)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "factory.yaml"
    path.write_text(f"state_dir: {tmp_path / 'state'}\n", encoding="utf-8")
    return path


def _run(monkeypatch: pytest.MonkeyPatch, config: Path, *typed: str) -> Result:
    answers: Iterator[str] = iter(typed)

    def ask(prompt: str = "") -> str:
        try:
            return next(answers)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr(getpass, "getpass", ask)
    return CliRunner().invoke(app, ["--config", str(config), "web", "set-password"])


def _db(config: Path) -> Database:
    return Database(config.parent / "state" / "factory.db")


def test_sets_the_password_while_a_server_is_running(monkeypatch: pytest.MonkeyPatch, config: Path) -> None:
    assert _run(monkeypatch, config, PASSWORD, PASSWORD).exit_code == 0
    db = _db(config)
    server = Auth(db)
    token = server.login(PASSWORD).token
    r = _run(monkeypatch, config, "another long password", "another long password")
    assert r.exit_code == 0, r.output
    assert "another long password" not in r.output
    assert server.session(token) is None
    server.login("another long password")
    db.close()


@pytest.mark.parametrize(
    "typed,message",
    [
        (("too short",), "12 to 1024"),
        ((PASSWORD, PASSWORD + "!"), "differ"),
        ((PASSWORD, "short"), "12 to 1024"),
        ((), "no password"),
    ],
)
def test_refusals_change_nothing(
    monkeypatch: pytest.MonkeyPatch, config: Path, typed: tuple[str, ...], message: str
) -> None:
    r = _run(monkeypatch, config, *typed)
    assert r.exit_code == 2 and message in r.output
    db = _db(config)
    assert not Auth(db).has_password()
    db.close()


def test_visible_input_is_refused(monkeypatch: pytest.MonkeyPatch, config: Path) -> None:
    def echoing(prompt: str = "") -> str:
        warnings.warn("echo", getpass.GetPassWarning, stacklevel=2)
        return PASSWORD

    monkeypatch.setattr(getpass, "getpass", echoing)
    r = CliRunner().invoke(app, ["--config", str(config), "web", "set-password"])
    assert r.exit_code == 2 and "cannot hide" in r.output


def test_no_argument_takes_the_password(monkeypatch: pytest.MonkeyPatch, config: Path) -> None:
    for extra in (PASSWORD, "--password=" + PASSWORD):
        r = CliRunner().invoke(app, ["--config", str(config), "web", "set-password", extra])
        assert r.exit_code == 2


def test_cli_needs_no_web_extra() -> None:
    code = (
        "import sys; sys.modules['fastapi'] = sys.modules['uvicorn'] = None\n"
        "from typer.testing import CliRunner\n"
        "from factory.cli import app\n"
        "r = CliRunner().invoke(app, ['web', 'set-password', '--help'])\n"
        "sys.exit(r.exit_code)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
