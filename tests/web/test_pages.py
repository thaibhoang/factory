"""The UI build, served without a session, and the policy on every answer (FEAT-003.AC1-AC5)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message

import factory
from factory.web import pages
from factory.web.app import create_app
from factory.web.auth import Auth
from factory.web.guard import Guard
from factory.web.pages import ui_dir
from tests.web.conftest import BASE, PASSWORD

POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
INDEX = b'<!doctype html><script type="module" src="/assets/app.js"></script>'


def _build(dist: Path) -> None:
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_bytes(INDEX)
    (dist / "assets" / "app.js").write_bytes(b"export {}")
    (dist / "assets" / "app.css").write_bytes(b"body {}")
    (dist / "assets" / "font.woff2").write_bytes(b"\0\xff")
    (dist / "assets" / "other.bin").write_bytes(b"?")


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    path = tmp_path / "dist"
    _build(path)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "secret").write_text("secret")
    return path


def _client(auth: Auth, ui: Path | None, service: Any = None) -> TestClient:
    app = create_app(service or MagicMock(), auth, host="127.0.0.1", ui=ui)
    return TestClient(app, base_url=BASE, headers={"Origin": BASE})


@pytest.fixture
def web(auth: Auth, dist: Path) -> TestClient:
    return _client(auth, dist)


def _guarded(response: Any) -> None:
    assert response.headers["content-security-policy"] == POLICY
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "path,content_type,body",
    [
        ("/", "text/html; charset=utf-8", INDEX),
        ("/index.html", "text/html; charset=utf-8", INDEX),
        ("/assets/app.js", "text/javascript; charset=utf-8", b"export {}"),
        ("/assets/app.css", "text/css; charset=utf-8", b"body {}"),
        ("/assets/font.woff2", "font/woff2", b"\0\xff"),
        ("/assets/other.bin", "application/octet-stream", b"?"),
    ],
)
def test_the_build_needs_no_session(web: TestClient, path: str, content_type: str, body: bytes) -> None:
    r = web.get(path)
    assert (r.status_code, r.headers["content-type"], r.content) == (200, content_type, body)
    _guarded(r)
    assert web.head(path).status_code == 200


@pytest.mark.parametrize("path", ["/api", "/api/x", "/api%2Fsession"])
def test_api_paths_still_need_a_session(web: TestClient, path: str) -> None:
    r = web.get(BASE + path)
    assert r.status_code == 401
    _guarded(r)


def test_login_works(web: TestClient) -> None:
    assert web.post("/api/login", json={"password": PASSWORD}).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "//api/session",
        "/API/session",
        "/%2e%2e/out/secret",
        "/assets/%2e%2e/%2e%2e/out/secret",
        "/..%2Fout%2Fsecret",
        "/assets%2F%2Fapp.js",
        "/assets//app.js",
        "/assets/app.js%00",
        "/assets",
        "/assets/",
    ],
)
def test_other_addresses_are_not_found(web: TestClient, path: str) -> None:
    r = web.get(BASE + path)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert "secret" not in r.text
    _guarded(r)


def _raw_get(app: Any, path: str) -> tuple[int, bytes]:
    """With the path as the server has decoded it: a test client would normalize some of these."""
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": path, "headers": [(b"host", b"127.0.0.1")]}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


def test_nothing_outside_the_build_is_served(auth: Auth, dist: Path) -> None:
    out = dist.parent / "out"
    (dist / "file").symlink_to(out / "secret")
    (dist / "dir").symlink_to(out, target_is_directory=True)
    (dist / "loop").symlink_to("loop")
    os.mkfifo(dist / "fifo")
    app = create_app(MagicMock(), auth, host="127.0.0.1", ui=dist)
    assert _raw_get(app, "/assets/app.js") == (200, b"export {}")
    for path in (
        "/../out/secret",
        "/assets/../../out/secret",
        "/./index.html",
        f"/{out}/secret",
        str(out / "secret"),
        "/assets\\app.js",
        "/a\0b",
        "/\ud800",
        "/" + "a" * 5000,
        "/file",
        "/dir",
        "/dir/secret",
        "/loop",
        "/fifo",
        "",
        "*",
    ):
        status, body = _raw_get(app, path)
        assert status == 404 and b"secret" not in body, path


def test_an_index_outside_the_build_is_not_served(web: TestClient, dist: Path) -> None:
    (dist / "index.html").unlink()
    (dist / "index.html").symlink_to(dist.parent / "out" / "secret")
    r = web.get("/")
    assert r.status_code == 200 and "secret" not in r.text


def test_a_file_over_the_limit_is_not_served(web: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pages, "MAX_FILE", 3)
    assert web.get("/assets/app.js").status_code == 404


def test_writes_outside_api(web: TestClient) -> None:
    for headers, status in (({"Origin": "http://evil.example"}, 403), ({}, 404)):
        r = web.post("/", headers=headers)
        assert r.status_code == status
        _guarded(r)


def test_every_answer_carries_the_policy(auth: Auth, dist: Path) -> None:
    def boom() -> None:
        raise RuntimeError("boom")

    client = _client(auth, dist)
    answers = [
        client.get("/"),
        client.get("/", headers={"Host": "evil.example"}),
        client.get("/api/session"),
        client.post("/", headers={"Origin": "null"}),
        client.get("/nothing"),
    ]
    client.cookies.set("factory_session", auth.login(PASSWORD).token)
    answers += [client.get("/api/session"), client.get("/api/nothing")]
    guard = client.app
    assert isinstance(guard, Guard) and isinstance(guard.app, FastAPI)
    guard.app.add_api_route("/api/boom", boom)
    answers.append(client.get("/api/boom"))
    assert [r.status_code for r in answers] == [200, 400, 401, 403, 404, 200, 404, 500]
    for r in answers:
        _guarded(r)


@pytest.mark.parametrize("built", [False, None])
def test_without_a_build(auth: Auth, tmp_path: Path, built: bool | None) -> None:
    client = _client(auth, None if built is None else tmp_path / "dist")
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"] == "text/html; charset=utf-8"
    assert '<html lang="vi">' in r.text and "npm run build" in r.text
    assert str(tmp_path) not in r.text
    assert "<script" not in r.text and "<style" not in r.text and "style=" not in r.text
    _guarded(r)
    assert client.get("/index.html").status_code == 404
    assert client.get("/api/session").status_code == 401


def test_a_build_made_after_the_start_is_shown(auth: Auth, tmp_path: Path) -> None:
    client = _client(auth, tmp_path / "dist")
    assert client.get("/").content != INDEX
    _build(tmp_path / "dist")
    assert client.get("/").content == INDEX


def _install(monkeypatch: pytest.MonkeyPatch, package: Path) -> None:
    package.mkdir(parents=True)
    monkeypatch.setattr(factory, "__file__", str(package / "__init__.py"))


def _checkout(root: Path) -> None:
    (root / "ui").mkdir(parents=True)
    (root / "ui" / "package.json").write_text("{}")
    (root / "pyproject.toml").write_text("")


def test_ui_dir_of_a_checkout_from_any_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "checkout"
    _checkout(root)
    _install(monkeypatch, root / "src" / "factory")
    _checkout(tmp_path / "project")  # where agents write
    monkeypatch.chdir(tmp_path / "project")
    assert ui_dir() == root / "ui" / "dist"


def test_ui_dir_outside_a_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _checkout(tmp_path)
    _install(monkeypatch, tmp_path / "site-packages" / "factory")
    monkeypatch.chdir(tmp_path)
    assert ui_dir() is None


@pytest.mark.parametrize("missing", ["pyproject.toml", "ui/package.json"])
def test_ui_dir_needs_the_whole_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    _checkout(tmp_path)
    (tmp_path / missing).unlink()
    _install(monkeypatch, tmp_path / "src" / "factory")
    assert ui_dir() is None
