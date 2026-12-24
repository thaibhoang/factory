"""Every failure is answered as `{"error": {"code", "message", "data"}}` (FEAT-002.AC21)."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from factory.human import AlreadyClosed, HumanError, KeyConflict, NotFound, RepoUnreadable
from factory.web.auth import Blocked, WrongPassword

log = logging.getLogger(__name__)

_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6


class AsciiJSONResponse(JSONResponse):
    """Stored agent text may hold lone surrogates, which cannot be sent as UTF-8."""

    def render(self, content: Any) -> bytes:
        return json.dumps(content, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


def error(
    status: int,
    code: str,
    message: str,
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> AsciiJSONResponse:
    body = {"error": {"code": code, "message": message, "data": data}}
    return AsciiJSONResponse(body, status_code=status, headers=headers)


def from_exception(exc: Exception) -> AsciiJSONResponse:
    """The answer for an exception; what the client must not see goes to the log."""
    if isinstance(exc, WrongPassword):
        return error(401, "wrong_password", "wrong password")
    if isinstance(exc, Blocked):
        return error(
            429,
            "login_blocked",
            f"too many wrong passwords: try again in {exc.retry_after} s",
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, HumanError) and not isinstance(exc, RepoUnreadable):  # its message has a path
        return _refused(exc)
    busy = isinstance(exc, sqlite3.OperationalError) and (
        getattr(exc, "sqlite_errorcode", 0) & 0xFF in (_SQLITE_BUSY, _SQLITE_LOCKED)
    )
    if busy:
        log.warning("database busy: %s", exc)
        return error(503, "busy", "the database is busy: try again")
    log.error("request failed", exc_info=exc)
    return error(500, "internal", "internal error: see the server log")


def _refused(exc: HumanError) -> AsciiJSONResponse:
    """What the service will not do; its message is for the human."""
    if isinstance(exc, NotFound):
        return error(404, "not_found", str(exc))
    if isinstance(exc, AlreadyClosed):
        closed = exc.request.model_dump(mode="json", include={"state", "answer", "closed_by", "closed_at"})
        return error(409, "already_closed", str(exc), closed)
    if isinstance(exc, KeyConflict):
        return error(409, "key_conflict", str(exc))
    return error(422, "invalid", str(exc))


async def _failed(request: Request, exc: Exception) -> AsciiJSONResponse:
    return from_exception(exc)


async def _http(request: Request, exc: Exception) -> AsciiJSONResponse:
    assert isinstance(exc, HTTPException)
    if exc.status_code in (404, 405):
        return error(404, "not_found", "no such endpoint")
    if exc.status_code == 400:  # FastAPI could not decode the body
        return error(422, "invalid", "the request body cannot be read")
    log.error("unexpected HTTP error %s: %s", exc.status_code, exc.detail)
    return error(500, "internal", "internal error: see the server log")


async def _invalid(request: Request, exc: Exception) -> AsciiJSONResponse:
    """Never repeats the input (FastAPI's default does): it may be the password."""
    assert isinstance(exc, RequestValidationError)
    if request.url.path == "/api/login":
        return error(422, "invalid", 'expected a JSON object {"password": "..."}')
    parts = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
    return error(422, "invalid", "; ".join(parts))


def install(app: FastAPI) -> None:
    app.add_exception_handler(HTTPException, _http)
    app.add_exception_handler(RequestValidationError, _invalid)
    for kind in (WrongPassword, Blocked, HumanError, sqlite3.OperationalError, Exception):
        app.add_exception_handler(kind, _failed)
