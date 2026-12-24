"""What stands in front of every endpoint (FEAT-002.AC8-AC10, AC21, AC22)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message

from factory.web.auth import Auth
from factory.web.guard import MAX_BODY, Guard
from tests.web.conftest import BASE, PASSWORD

JSON = {"Content-Type": "application/json"}


@pytest.fixture
def touched(app: Guard, service: MagicMock) -> list[str]:
    """Endpoints that stand for the real ones, to see whether a request gets through."""
    calls: list[str] = []

    def probe(request: dict[str, Any] | None = None) -> dict[str, bool]:
        calls.append("called")
        service.touch()
        return {"ok": True}

    fastapi: Any = app.app
    fastapi.add_api_route("/api/probe", probe, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    return calls


def _auth(token: str) -> dict[str, str]:
    return {"Cookie": f"factory_session={token}"}


def _refused(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message", "data"}
    assert body["error"]["code"] == code and body["error"]["message"] and body["error"]["data"] is None
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/probe"),
        ("POST", "/api/probe"),
        ("DELETE", "/api/probe"),
        ("HEAD", "/api/probe"),
        ("OPTIONS", "/api/probe"),
        ("GET", "/api/session"),
        ("POST", "/api/logout"),
        ("GET", "/api/login"),
        ("PUT", "/api/login"),
        ("POST", "/api/login/"),
    ],
)
@pytest.mark.parametrize("cookie", [None, "unknown"])
def test_everything_but_login_needs_a_session(
    client: TestClient,
    touched: list[str],
    service: MagicMock,
    method: str,
    path: str,
    cookie: str | None,
) -> None:
    r = client.request(method, path, headers=_auth(cookie) if cookie else {})
    assert r.status_code == 401
    if method != "HEAD":
        _refused(r, 401, "no_session")
    assert not touched and not service.method_calls


@pytest.mark.parametrize(
    "path,status",
    [("/", 200), ("/nothing", 404), ("/docs", 404), ("/redoc", 404), ("/openapi.json", 404)],
)
@pytest.mark.parametrize("cookie", [None, "unknown"])
def test_outside_api_needs_no_session_and_reaches_no_endpoint(
    client: TestClient,
    touched: list[str],
    service: MagicMock,
    path: str,
    status: int,
    cookie: str | None,
) -> None:
    r = client.get(path, headers=_auth(cookie) if cookie else {})
    assert r.status_code == status
    if status == 404:
        _refused(r, 404, "not_found")
    else:
        assert r.headers["content-type"].startswith("text/html")
    assert not touched and not service.method_calls


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/nothing", "/api/session/"])
def test_unknown_paths_and_docs_are_not_found(client: TestClient, token: str, path: str) -> None:
    _refused(client.get(path, headers=_auth(token), follow_redirects=False), 404, "not_found")


def test_wrong_method_is_not_found(client: TestClient, token: str) -> None:
    _refused(client.put("/api/session", headers=_auth(token)), 404, "not_found")


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "",
        "null",
        "http://127.0.0.1:3000",
        "http://127.0.0.1",
        "http://localhost:8765",
        "https://127.0.0.1:8765",
        "http://evil.example:8765",
        "http://127.0.0.1:8765/",
        "http://127.0.0.1:8765.evil.example",
    ],
)
@pytest.mark.parametrize("path", ["/api/probe", "/api/login", "/api/logout"])
def test_cross_site_requests_are_refused(
    app: Guard,
    auth: Auth,
    token: str,
    touched: list[str],
    service: MagicMock,
    origin: str | None,
    path: str,
) -> None:
    client = TestClient(app, base_url=BASE)
    headers = _auth(token) | ({} if origin is None else {"Origin": origin})
    r = client.post(path, headers=headers, json={"password": PASSWORD})
    _refused(r, 403, "cross_site")
    assert "set-cookie" not in r.headers
    assert not touched and not service.method_calls
    assert auth.session(token) is not None
    assert len(auth.repo.db.query("SELECT * FROM web_sessions")) == 1


def test_two_origins_are_refused(app: Guard, token: str, touched: list[str]) -> None:
    client = TestClient(app, base_url=BASE)
    headers = [("Origin", BASE), ("Origin", BASE), ("Cookie", f"factory_session={token}")]
    _refused(client.post("/api/probe", headers=headers), 403, "cross_site")
    assert not touched


@pytest.mark.parametrize(
    "host,origin",
    [
        ("localhost:9999", "http://localhost:9999"),  # an SSH tunnel on another local port
        ("[::1]:8765", "http://[::1]:8765"),
        ("LocalHost", "http://localhost:80"),
        ("127.0.0.1:80", "http://127.0.0.1"),
    ],
)
def test_local_names_on_any_port(
    client: TestClient, token: str, touched: list[str], host: str, origin: str
) -> None:
    r = client.post("/api/probe", headers=_auth(token) | {"Host": host, "Origin": origin})
    assert r.status_code == 200, r.text
    assert touched


@pytest.mark.parametrize(
    "host",
    ["evil.example", "127.0.0.1.evil.example:8765", "0.0.0.0:8765", "::1", "[::1]x", "localhost:x", ""],
)
@pytest.mark.parametrize("path", ["/api/probe", "/api/login", "/nothing"])
def test_foreign_host_names_are_refused(
    client: TestClient, token: str, touched: list[str], service: MagicMock, host: str, path: str
) -> None:
    headers = _auth(token) | {"Host": host, "Origin": f"http://{host}"}
    _refused(client.post(path, headers=headers, json={"password": PASSWORD}), 400, "bad_host")
    _refused(client.get(path, headers=headers), 400, "bad_host")
    assert not touched and not service.method_calls


@pytest.mark.parametrize(
    "bound,host,allowed",
    [
        ("0.0.0.0", "evil.example", False),
        ("0.0.0.0", "0.0.0.0", False),
        ("::", "[::]", False),
        ("::", "evil.example", False),
        ("192.168.1.5", "192.168.1.5:8765", True),
        ("192.168.1.5", "192.168.1.6", False),
        ("fd00:0:0::1", "[fd00::1]:8765", True),
        ("Box.lan", "box.lan:8765", True),
    ],
)
def test_the_host_option_adds_only_itself(auth: Auth, bound: str, host: str, allowed: bool) -> None:
    client = TestClient(Guard(MagicMock(), auth, host=bound, pages=MagicMock()), base_url=BASE)
    r = client.get("/api/session", headers={"Host": host})
    assert r.status_code == (401 if allowed else 400)


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
@pytest.mark.parametrize("path", ["/api/probe", "/api/login"])
def test_a_body_must_be_json(
    client: TestClient, token: str, touched: list[str], content_type: str | None, path: str
) -> None:
    headers = _auth(token) | ({"Content-Type": content_type} if content_type else {})
    r = client.post(path, headers=headers, content=f'{{"password": "{PASSWORD}"}}')
    _refused(r, 422, "invalid")
    assert not touched and "set-cookie" not in r.headers


def test_an_empty_body_needs_no_type(client: TestClient, token: str, touched: list[str]) -> None:
    assert client.post("/api/probe", headers=_auth(token)).status_code == 200
    r = client.post("/api/probe", headers=_auth(token) | {"Content-Type": "application/json; charset=utf-8"})
    assert r.status_code == 200
    assert len(touched) == 2


@pytest.mark.parametrize("chunked", [False, True])
def test_body_limit(client: TestClient, token: str, touched: list[str], chunked: bool) -> None:
    def send(size: int) -> Any:
        body = b'{"a":"' + b"x" * (size - 8) + b'"}'
        assert len(body) == size

        def chunks() -> Iterator[bytes]:  # no Content-Length
            for i in range(0, size, 65536):
                yield body[i : i + 65536]

        return client.post("/api/probe", headers=_auth(token) | JSON, content=chunks() if chunked else body)

    assert send(MAX_BODY).status_code == 200
    _refused(send(MAX_BODY + 1), 413, "too_large")
    assert len(touched) == 1


@pytest.mark.parametrize("body", [b"{", b"\xff\xfe\x00", b"[" * 100_000])
def test_a_body_that_cannot_be_read(client: TestClient, token: str, touched: list[str], body: bytes) -> None:
    _refused(client.post("/api/probe", headers=_auth(token) | JSON, content=body), 422, "invalid")
    assert not touched


def _busy() -> sqlite3.OperationalError:
    exc = sqlite3.OperationalError("database is locked")
    exc.sqlite_errorcode = 5 | (2 << 8)  # an extended code of SQLITE_BUSY
    return exc


@pytest.mark.parametrize(
    "exc,status,code",
    [
        (_busy(), 503, "busy"),
        (sqlite3.OperationalError("no such table: secret_table"), 500, "internal"),
        (RuntimeError("SELECT * FROM /srv/secret_table"), 500, "internal"),
    ],
)
@pytest.mark.parametrize("where", ["endpoint", "guard"])
def test_failures_show_nothing_internal(
    app: Guard,
    client: TestClient,
    auth: Auth,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    status: int,
    code: str,
    where: str,
) -> None:
    def fail(*args: object) -> None:
        raise exc

    if where == "guard":
        monkeypatch.setattr(auth, "session", fail)
        r = client.get("/api/session", headers=_auth(token))
    else:
        monkeypatch.setattr(auth, "logout", fail)
        r = client.post("/api/logout", headers=_auth(token))
    _refused(r, status, code)
    assert "secret_table" not in r.text and "Traceback" not in r.text
    records = [x for x in caplog.records if x.name == "factory.web.errors"]
    assert len(records) == 1
    assert records[0].levelno == (logging.WARNING if status == 503 else logging.ERROR)


def test_websockets_are_closed(app: Guard, service: MagicMock) -> None:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "websocket.connect"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(app({"type": "websocket", "path": "/api/session", "headers": []}, receive, send))
    assert sent == [{"type": "websocket.close"}]
