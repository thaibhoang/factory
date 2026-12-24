"""Log in, ask for the session, log out (FEAT-002.AC4-AC7, AC21, AC22)."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from factory.store.db import Database
from factory.web.app import create_app
from factory.web.auth import Auth
from factory.web.guard import Guard
from tests.fakes import FakeClock
from tests.web.conftest import BASE, PASSWORD, WRONG


def _login(client: TestClient, password: str = PASSWORD) -> Any:
    client.cookies.clear()
    return client.post("/api/login", json={"password": password})


def _token(response: Any) -> str:
    return str(response.headers["set-cookie"].split(";")[0].removeprefix("factory_session="))


def _session(client: TestClient, token: str) -> Any:
    client.cookies.clear()
    return client.get("/api/session", headers={"Cookie": f"factory_session={token}"})


def test_login_sets_the_cookie(client: TestClient, db: Database, clock: FakeClock) -> None:
    start = clock.t
    r = _login(client)
    assert r.status_code == 200
    expires_at = datetime.fromisoformat(r.json()["expires_at"])
    assert set(r.json()) == {"expires_at"}
    assert timedelta(days=7) <= expires_at - start < timedelta(days=7, seconds=1)
    attributes = dict(
        (k.strip().lower(), v) for k, _, v in (p.partition("=") for p in r.headers["set-cookie"].split(";"))
    )
    assert set(attributes) == {"factory_session", "expires", "httponly", "max-age", "path", "samesite"}
    assert attributes["path"] == "/" and attributes["samesite"].lower() == "strict"
    assert attributes["max-age"] == str(7 * 86400)
    assert parsedate_to_datetime(attributes["expires"]) == expires_at.replace(microsecond=0)
    token = _token(r)
    assert len(token) >= 32 and token != _token(_login(client))
    assert token not in "\n".join(db.conn.iterdump())
    assert _session(client, token).json() == r.json()


def test_wrong_password_and_block(client: TestClient) -> None:
    for _ in range(5):
        r = _login(client, WRONG)
        assert r.status_code == 401 and r.json()["error"]["code"] == "wrong_password"
        assert "set-cookie" not in r.headers
    r = _login(client)
    assert r.status_code == 429 and r.json()["error"]["code"] == "login_blocked"
    assert r.headers["retry-after"] == "60" and "set-cookie" not in r.headers


def test_logout_ends_only_this_session(client: TestClient) -> None:
    one, two = _token(_login(client)), _token(_login(client))
    client.cookies.clear()
    r = client.post("/api/logout", headers={"Cookie": f"factory_session={one}"})
    assert r.status_code == 204 and not r.content
    cookie = r.headers["set-cookie"]
    assert cookie.startswith('factory_session="";') and "Max-Age=0" in cookie and "Path=/" in cookie
    assert _session(client, one).status_code == 401
    assert _session(client, two).status_code == 200


def test_the_session_ends(client: TestClient, auth: Auth, clock: FakeClock) -> None:
    token = _token(_login(client))
    clock.advance(7 * 86400 - 1)
    assert _session(client, token).status_code == 200
    clock.advance(1)
    assert _session(client, token).status_code == 401
    token = _token(_login(client))
    auth.set_password("another long password")
    assert _session(client, token).status_code == 401


def test_a_restart_keeps_the_session(client: TestClient, db: Database, clock: FakeClock) -> None:
    token = _token(_login(client))
    other = Database(db.path)
    restarted = create_app(MagicMock(), Auth(other, clock), host="127.0.0.1")
    assert isinstance(restarted, Guard)
    assert _session(TestClient(restarted, base_url=BASE), token).status_code == 200
    other.close()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"password": 123456789012},
        {"password": PASSWORD, "extra": 1},
        {"pass": PASSWORD},
        {PASSWORD: PASSWORD},
        [PASSWORD],
        PASSWORD,
    ],
)
def test_bad_input_is_not_repeated(client: TestClient, body: object) -> None:
    r = client.post("/api/login", json=body)
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid"
    assert PASSWORD not in r.text and "123456789012" not in r.text


def test_text_that_is_no_password(client: TestClient) -> None:
    r = client.post(
        "/api/login",
        content=b'{"password": "\\ud800 lone surrogate"}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code in (401, 422) and "surrogate" not in r.json()["error"]["message"]


def test_nothing_secret_leaks(client: TestClient, db: Database, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    ok = _login(client)
    token = _token(ok)
    answers = [ok, _login(client, WRONG), client.post("/api/login", json={"password": PASSWORD, "x": 1})]
    answers.append(_session(client, token))
    client.cookies.clear()
    answers.append(client.post("/api/logout", headers={"Cookie": f"factory_session={token}"}))
    answers.append(_session(client, token))
    secrets = [PASSWORD, WRONG, token, hashlib.sha256(token.encode()).hexdigest()]
    secrets.append(db.query("SELECT password_hash FROM web_account")[0][0])
    events = [str(tuple(row)) for row in db.query("SELECT * FROM events")]
    seen = "\n".join([caplog.text, *events, *(a.text for a in answers)])
    for secret in secrets:
        assert secret not in seen
    for a in answers:
        assert a.headers["cache-control"] == "no-store"
        assert a.headers["x-content-type-options"] == "nosniff"
