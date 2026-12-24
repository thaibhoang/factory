from __future__ import annotations

import hashlib
import threading
import unicodedata
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Literal

import pytest

from factory.store.db import Database
from factory.web import auth as auth_module
from factory.web.auth import Auth, Blocked, PasswordError, WrongPassword
from tests.fakes import FakeClock

PASSWORD = "correct horse battery"
WRONG = "wrong horse battery"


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


def _wrong(auth: Auth, times: int) -> None:
    for _ in range(times):
        with pytest.raises(WrongPassword):
            auth.login(WRONG)


def _blocked_for(auth: Auth) -> int:
    with pytest.raises(Blocked) as e:
        auth.login(PASSWORD)
    return e.value.retry_after


def _spy(monkeypatch: pytest.MonkeyPatch, before: Callable[[], None] = lambda: None) -> list[str]:
    checked: list[str] = []
    real = auth_module.verify_password

    def verify(password: str, stored: str) -> bool:
        checked.append(password)
        before()
        return real(password, stored)

    monkeypatch.setattr(auth_module, "verify_password", verify)
    return checked


def test_shipped_scrypt_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    stored = auth_module.hash_password(PASSWORD)
    kind, n, r, p, salt, _ = stored.split("$")
    assert (kind, n, r, p, len(bytes.fromhex(salt))) == ("scrypt", "32768", "8", "3", 16)
    assert auth_module.verify_password(PASSWORD, stored)
    assert not auth_module.verify_password(WRONG, stored)


def test_only_salted_hashes_are_stored(auth: Auth, db: Database) -> None:
    first = db.query("SELECT password_hash FROM web_account")[0][0]
    auth.set_password(PASSWORD)
    assert db.query("SELECT password_hash FROM web_account")[0][0] != first
    session = auth.login(PASSWORD)
    dump = "\n".join(db.conn.iterdump())
    assert PASSWORD not in dump and session.token not in dump
    assert hashlib.sha256(session.token.encode()).hexdigest() in dump


@pytest.mark.parametrize("password", ["x" * 11, "x" * 1025, "x" * 12 + "\ud800"])
def test_bad_password_changes_nothing(auth: Auth, password: str) -> None:
    token = auth.login(PASSWORD).token
    with pytest.raises(PasswordError):
        auth.set_password(password)
    with pytest.raises(WrongPassword):
        auth.login(password)
    assert auth.session(token) is not None
    auth.login(PASSWORD)


@pytest.mark.parametrize("length", [12, 1024])
def test_length_limits_are_allowed(auth: Auth, length: int) -> None:
    auth.set_password("x" * length)
    auth.login("x" * length)


@pytest.mark.parametrize("set_form,login_form", [("NFC", "NFD"), ("NFD", "NFC")])
def test_unicode_forms_are_the_same_password(
    auth: Auth, set_form: Literal["NFC", "NFD"], login_form: Literal["NFC", "NFD"]
) -> None:
    password = "mật khẩu của tôi là bí mật, việc"
    auth.set_password(unicodedata.normalize(set_form, password))
    auth.login(unicodedata.normalize(login_form, password))


def test_login_without_a_password_set(db: Database) -> None:
    with pytest.raises(WrongPassword):
        Auth(db).login(PASSWORD)


def test_session_lasts_seven_days_and_is_not_extended(auth: Auth, clock: FakeClock) -> None:
    before = clock.t
    session = auth.login(PASSWORD)
    assert timedelta(days=7) <= session.expires_at - before < timedelta(days=7, seconds=1)
    clock.advance(7 * 86400 - 1)
    assert auth.session(session.token) == session.expires_at
    clock.advance(1)
    assert auth.session(session.token) is None


def test_logout_ends_only_that_session_and_restart_keeps_it(
    auth: Auth, db: Database, clock: FakeClock
) -> None:
    one, two = auth.login(PASSWORD).token, auth.login(PASSWORD).token
    assert one != two
    other = Database(db.path)
    restarted = Auth(other, clock)
    assert restarted.session(one) is not None
    restarted.logout(one)
    assert auth.session(one) is None
    assert auth.session(two) is not None
    assert auth.session("unknown") is None
    other.close()


def test_new_password_ends_sessions_and_block(auth: Auth) -> None:
    token = auth.login(PASSWORD).token
    _wrong(auth, 5)
    assert auth.session(token) is not None  # a block leaves open sessions alone
    auth.set_password("another long password")
    assert auth.session(token) is None
    auth.login("another long password")


def test_expired_sessions_are_deleted_at_login(auth: Auth, db: Database, clock: FakeClock) -> None:
    auth.login(PASSWORD)
    clock.advance(8 * 86400)
    auth.login(PASSWORD)
    assert len(db.query("SELECT * FROM web_sessions")) == 1


def test_block_doubles_up_to_the_cap(auth: Auth, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _spy(monkeypatch)
    _wrong(auth, 5)
    for seconds in (60, 120, 240, 480, 900, 900):
        assert _blocked_for(auth) == seconds
        n = len(checked)
        clock.advance(seconds - 1)
        assert _blocked_for(auth) == 1
        assert len(checked) == n  # not checked while blocked
        clock.advance(1)
        _wrong(auth, 1)  # one check, then blocked again


def test_success_resets_the_count(auth: Auth) -> None:
    for _ in range(2):
        _wrong(auth, 4)
        auth.login(PASSWORD)


@pytest.mark.parametrize("processes", [1, 2])
def test_simultaneous_logins_get_five_checks(
    auth: Auth, db: Database, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, processes: int
) -> None:
    checked = _spy(monkeypatch)
    dbs = [db, *(Database(db.path) for _ in range(processes - 1))]
    auths = [Auth(d, clock) for d in dbs]
    results: list[type[Exception]] = []

    def attempt(a: Auth) -> None:
        try:
            a.login(WRONG)
        except (WrongPassword, Blocked) as e:
            results.append(type(e))

    threads = [threading.Thread(target=attempt, args=(auths[i % processes],)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(checked) == 5
    assert results.count(WrongPassword) == 5 and results.count(Blocked) == 15
    for d in dbs[1:]:
        d.close()


def test_password_changed_during_the_check(auth: Auth, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    other = Database(db.path)
    _spy(monkeypatch, lambda: Auth(other).set_password("another long password"))
    with pytest.raises(WrongPassword):
        auth.login(PASSWORD)
    assert not db.query("SELECT * FROM web_sessions")
    other.close()
