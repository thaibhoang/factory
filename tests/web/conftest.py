from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from factory.store.db import Database
from factory.web import auth as auth_module
from factory.web.app import create_app
from factory.web.auth import Auth
from factory.web.guard import Guard
from tests.fakes import FakeClock

PASSWORD = "correct horse battery"
WRONG = "wrong horse battery"
BASE = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "SCRYPT_N", 2**4)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    d = Database(tmp_path / "factory.db")
    yield d
    d.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def auth(db: Database, clock: FakeClock) -> Auth:
    a = Auth(db, clock)
    a.set_password(PASSWORD)
    return a


@pytest.fixture
def service() -> MagicMock:
    return MagicMock()


@pytest.fixture
def app(service: MagicMock, auth: Auth) -> Guard:
    guard = create_app(service, auth, host="127.0.0.1")
    assert isinstance(guard, Guard)
    return guard


@pytest.fixture
def client(app: Guard) -> TestClient:
    """A browser on the server's own page. Its clock is not the fake one."""
    return TestClient(app, base_url=BASE, headers={"Origin": BASE})


@pytest.fixture
def token(auth: Auth) -> str:
    return auth.login(PASSWORD).token
