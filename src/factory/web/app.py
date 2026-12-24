"""The web API: the FastAPI app behind the guard. Handlers parse input; rules live in the services."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request, Response
from starlette.types import ASGIApp

from factory.human import HumanService
from factory.web import api, errors
from factory.web.api import Body
from factory.web.auth import SESSION_S, Auth
from factory.web.guard import COOKIE, SESSION_KEY, Guard
from factory.web.pages import Pages


class Login(Body):
    password: str


def _expiry(expires_at: datetime) -> dict[str, str]:
    return {"expires_at": expires_at.isoformat()}


def create_app(svc: HumanService, auth: Auth, *, host: str, ui: Path | None = None) -> ASGIApp:
    """`ui` is the directory of the UI build; None: there is no build."""
    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        default_response_class=errors.AsciiJSONResponse,
    )
    errors.install(app)
    app.include_router(api.router(svc))

    # plain `def`: run in the threadpool, as they wait for scrypt and the database
    @app.post("/api/login")
    def login(body: Login, response: Response) -> dict[str, str]:
        session = auth.login(body.password)
        response.set_cookie(
            COOKIE,
            session.token,
            max_age=SESSION_S,
            expires=session.expires_at,
            path="/",
            httponly=True,
            samesite="strict",
        )
        return _expiry(session.expires_at)

    @app.get("/api/session")
    def session(request: Request) -> dict[str, str]:
        return _expiry(request.scope[SESSION_KEY][1])

    @app.post("/api/logout", status_code=204)
    def logout(request: Request) -> Response:
        auth.logout(request.scope[SESSION_KEY][0])
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
        return response

    return Guard(app, auth, host=host, pages=Pages(ui))
