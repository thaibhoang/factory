"""The protection in front of the whole app (FEAT-002.AC8-AC10, AC22; FEAT-003.AC1-AC3).

A plain ASGI wrapper outside FastAPI, so that FastAPI's own answers (500 included) pass through it and no
route, known or unknown, can be reached around it. Only `/api` paths need a session and reach FastAPI; every
other path goes to the pages, which serve the UI build and nothing else.
"""

from __future__ import annotations

import ipaddress
import logging

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from factory.web.auth import Auth
from factory.web.errors import error, from_exception

log = logging.getLogger(__name__)

COOKIE = "factory_session"
SESSION_KEY = "factory.session"  # in the ASGI scope: (token, expires_at)
LOGIN = ("POST", "/api/login")
MAX_BODY = 1024 * 1024
POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_LOCAL = frozenset({"127.0.0.1", "localhost", "[::1]"})


def _allowed_names(host: str) -> frozenset[str]:
    """The names a `Host` header may carry. `0.0.0.0` and `::` are not names and add nothing."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return _LOCAL | {host.lower()}
    if address.is_unspecified:
        return _LOCAL
    return _LOCAL | {f"[{address.compressed}]" if address.version == 6 else address.compressed}


def _split_authority(value: str) -> tuple[str, str] | None:
    """(name, port) of `name[:port]`, in lower case, port 80 when none is given; None if malformed."""
    value = value.lower()
    if value.startswith("["):
        name, bracket, rest = value.partition("]")
        if not bracket or (rest and not rest.startswith(":")):
            return None
        name, colon, port = name + bracket, rest[:1], rest[1:]
    else:
        name, colon, port = value.partition(":")
    if colon and not (port.isascii() and port.isdigit()):
        return None
    return name, port or "80"


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


class Guard:
    def __init__(self, app: ASGIApp, auth: Auth, *, host: str, pages: ASGIApp) -> None:
        self.app = app
        self.pages = pages
        self.auth = auth
        self.names = _allowed_names(host)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close"})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def reply(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Content-Security-Policy"] = POLICY
            await send(message)

        try:
            await self._handle(scope, receive, reply)
        except Exception as exc:
            # once an answer is out, this is FastAPI re-raising what its handler has answered and logged
            if not started:
                await from_exception(exc)(scope, receive, reply)

    async def _handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = Headers(scope=scope)
        method = scope["method"]

        hosts = headers.getlist("host")
        target = _split_authority(hosts[0]) if len(hosts) == 1 else None
        if target is None or target[0] not in self.names:
            await error(400, "bad_host", "this server is not served under that name")(scope, receive, send)
            return

        if method not in ("GET", "HEAD"):
            origins = headers.getlist("origin")
            origin = origins[0].lower() if len(origins) == 1 else ""
            if not origin.startswith("http://") or _split_authority(origin[len("http://") :]) != target:
                await error(403, "cross_site", "the Origin header does not match")(scope, receive, send)
                return

        # one branch decides who needs a session and who answers, so that the two cannot disagree
        if not _is_api(scope["path"]):
            await self.pages(scope, receive, send)
            return

        if (method, scope["path"]) != LOGIN:
            token = Request(scope).cookies.get(COOKIE)
            # in a thread: a busy database must not block the event loop
            expires_at = await run_in_threadpool(self.auth.session, token) if token else None
            if expires_at is None:
                await error(401, "no_session", "log in first")(scope, receive, send)
                return
            scope[SESSION_KEY] = (token, expires_at)

        if method in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        await self._with_body(scope, receive, send)

    async def _with_body(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Read the body first: it must be JSON and at most 1 MiB, with or without `Content-Length`."""
        headers = Headers(scope=scope)
        is_json = headers.get("content-type", "").partition(";")[0].strip().lower() == "application/json"
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if body and not is_json:  # an empty body needs no type
                await error(422, "invalid", "the body must be application/json")(scope, receive, send)
                return
            if len(body) > MAX_BODY:
                await error(413, "too_large", "the body is larger than 1 MiB")(scope, receive, send)
                return
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
