"""`factory web` (FEAT-002.AC1, AC2)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from typer.testing import CliRunner, Result

from factory.cli import app
from factory.store.db import Database
from factory.web.auth import Auth
from factory.web.guard import Guard
from factory.web.pages import Pages, ui_dir
from tests.web.conftest import PASSWORD


def _config(tmp_path: Path, queue: str = "sqlite") -> Path:
    path = tmp_path / "factory.yaml"
    path.write_text(
        f"state_dir: {tmp_path / 'state'}\nplugins: [factory.queue]\nqueue: {{kind: {queue}}}\n",
        encoding="utf-8",
    )
    return path


def _set_password(tmp_path: Path) -> None:
    db = Database(tmp_path / "state" / "factory.db")
    Auth(db).set_password(PASSWORD)
    db.close()


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append({"app": app, **kw}))
    return calls


def _web(config: Path, *args: str) -> Result:
    return CliRunner().invoke(app, ["--config", str(config), "web", *args])


def test_starts_on_loopback(tmp_path: Path, served: list[dict[str, Any]]) -> None:
    config = _config(tmp_path)
    _set_password(tmp_path)
    r = _web(config)
    assert r.exit_code == 0, r.output
    assert "warning" not in r.output
    (call,) = served
    guard = call.pop("app")
    assert isinstance(guard, Guard)
    assert isinstance(guard.pages, Pages) and guard.pages.ui == ui_dir()
    assert call == {
        "host": "127.0.0.1",
        "port": 8765,
        "proxy_headers": False,
        "server_header": False,
        "ws": "none",
        "log_config": None,
    }


@pytest.mark.parametrize(
    "host,warns", [("::1", False), ("localhost", False), ("0.0.0.0", True), ("192.168.1.5", True)]
)
def test_host_and_port(tmp_path: Path, served: list[dict[str, Any]], host: str, warns: bool) -> None:
    config = _config(tmp_path)
    _set_password(tmp_path)
    r = _web(config, "--host", host, "--port", "9000")
    assert r.exit_code == 0, r.output
    assert (served[0]["host"], served[0]["port"]) == (host, 9000)
    assert ("unencrypted" in r.output) is warns


@pytest.mark.parametrize(
    "queue,password,args,message",
    [
        ("sqlite", False, (), "set-password"),
        ("memory", True, (), "kind: sqlite"),
        ("sqlite", True, ("--host", ""), "--host is empty"),
    ],
)
def test_refusals(
    tmp_path: Path,
    served: list[dict[str, Any]],
    queue: str,
    password: bool,
    args: tuple[str, ...],
    message: str,
) -> None:
    config = _config(tmp_path, queue)
    if password:
        _set_password(tmp_path)
    r = _web(config, *args)
    assert r.exit_code == 2 and message in r.output, r.output
    assert not served


@pytest.mark.parametrize("missing", ["fastapi", "uvicorn"])
def test_without_the_extra(tmp_path: Path, missing: str) -> None:
    code = (
        "import sys; sys.modules[sys.argv[1]] = None\n"
        "from factory.cli import app\n"
        "app(['--config', sys.argv[2], 'web'])\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code, missing, str(_config(tmp_path))],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2, r.stderr
    assert "uv sync --extra web" in r.stderr
