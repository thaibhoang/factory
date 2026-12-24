"""Password, sessions and the login block. The database is the only state (nothing is cached)."""

from __future__ import annotations

import hashlib
import hmac
import math
import secrets
import threading
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime

from factory.ports import Clock
from factory.store.db import Database
from factory.store.web import WebRepo
from factory.system import SystemClock

MIN_LENGTH, MAX_LENGTH = 12, 1024
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 3
SCRYPT_MAXMEM = 64 * 1024 * 1024
SESSION_S = 7 * 24 * 3600
FREE_ATTEMPTS = 5  # the block starts with this wrong password in a row
BLOCK_S, MAX_BLOCK_S = 60, 900


class PasswordError(ValueError):
    """The text cannot be a password."""


class WrongPassword(Exception):
    pass


class Blocked(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"login blocked for {retry_after} s")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Session:
    token: str
    expires_at: datetime


def encode_password(password: str) -> bytes:
    """The bytes that are hashed. NFKC: a terminal and a browser may encode the same letter differently."""
    text = unicodedata.normalize("NFKC", password)
    if not MIN_LENGTH <= len(text) <= MAX_LENGTH:
        raise PasswordError(f"the password needs {MIN_LENGTH} to {MAX_LENGTH} characters")
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        raise PasswordError("the password is not valid text") from None


def _scrypt(secret: bytes, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(secret, salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)


def hash_password(password: str) -> str:
    secret, salt = encode_password(password), secrets.token_bytes(16)
    digest = _scrypt(secret, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        secret = encode_password(password)
    except PasswordError:
        return False
    _, n, r, p, salt, digest = stored.split("$")
    return hmac.compare_digest(_scrypt(secret, bytes.fromhex(salt), int(n), int(r), int(p)).hex(), digest)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


class Auth:
    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self.repo = WebRepo(db)
        self.clock = clock or SystemClock()
        self._login = threading.Lock()  # one scrypt at a time

    def _now(self) -> float:
        return self.clock.now().timestamp()

    def has_password(self) -> bool:
        return self.repo.account() is not None

    def set_password(self, password: str) -> None:
        self.repo.set_password(hash_password(password), now=self._now())

    def login(self, password: str) -> Session:
        """A new session, or WrongPassword, or Blocked (then the password is not checked)."""
        with self._login:
            stored = self._count_attempt()
            if not verify_password(password, stored):
                raise WrongPassword
            with self.repo.db.tx():
                account = self.repo.account()
                if account is None or account[0] != stored:  # changed while it was being checked
                    raise WrongPassword
                self.repo.set_failures(0, None)
                token, now = secrets.token_urlsafe(32), self._now()
                self.repo.add_session(_token_hash(token), now=now, expires_at=now + SESSION_S)
        return Session(token, datetime.fromtimestamp(now + SESSION_S, UTC))

    def _count_attempt(self) -> str:
        """Count the attempt as wrong before the check, so that neither a second process nor a crash gets
        a free one. Returns the hash to check against."""
        with self.repo.db.tx():
            account = self.repo.account()
            if account is None:
                raise WrongPassword
            stored, failures, blocked_until = account
            now = self._now()
            if blocked_until is not None and blocked_until > now:
                raise Blocked(math.ceil(blocked_until - now))
            failures += 1
            blocked_until = None
            if failures >= FREE_ATTEMPTS:
                doublings = min(failures - FREE_ATTEMPTS, 10)  # far past the cap; keeps the number small
                blocked_until = now + min(BLOCK_S * 2**doublings, MAX_BLOCK_S)
            self.repo.set_failures(failures, blocked_until)
        return stored

    def session(self, token: str) -> datetime | None:
        """When the session ends, or None if there is no such session (any more)."""
        expires_at = self.repo.session_expiry(_token_hash(token), now=self._now())
        return None if expires_at is None else datetime.fromtimestamp(expires_at, UTC)

    def logout(self, token: str) -> None:
        self.repo.delete_session(_token_hash(token))
