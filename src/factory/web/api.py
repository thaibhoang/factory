"""The endpoints behind the session (FEAT-002.AC11-AC20). Each parses its input and asks `HumanService`.

Handlers are plain `def`: they run in the threadpool, as they wait for the database and git. They build the
response themselves, so that stored text reaches the client through `AsciiJSONResponse` only.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from factory.human import HumanService
from factory.models import Job
from factory.web.errors import AsciiJSONResponse

_BY = "web"


class Body(BaseModel):
    """Base of the request models."""

    model_config = ConfigDict(strict=True, extra="forbid")


def _utf8(value: str) -> str:
    """JSON may carry lone surrogates, which the database cannot store."""
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ValueError("the text is not valid Unicode") from None
    return value


Text = Annotated[str, AfterValidator(_utf8)]


class Submit(Body):
    key: Annotated[Text, Field(min_length=1, max_length=200)]
    request: Text


class Answer(Body):
    text: Text = ""
    add_budget: float | None = None


class Note(Body):
    note: Text = ""


def _decided(request_id: str, job: Job | None = None) -> AsciiJSONResponse:
    return AsciiJSONResponse(
        {"request": request_id, "role": job.role if job else None, "job": job.id if job else None}
    )


def router(svc: HumanService) -> APIRouter:
    api = APIRouter(prefix="/api")

    @api.get("/projects")
    def projects() -> AsciiJSONResponse:
        return AsciiJSONResponse(svc.projects())

    @api.post("/projects/{project}/features")
    def submit(project: str, body: Submit) -> AsciiJSONResponse:
        fid = svc.submit_once(project, body.request, key=body.key, by=_BY)
        return AsciiJSONResponse({"feature": fid}, status_code=201)

    @api.get("/projects/{project}/features")
    def features(project: str) -> AsciiJSONResponse:
        return AsciiJSONResponse(svc.features(project))

    @api.get("/projects/{project}/features/{feature}")
    def feature(project: str, feature: str) -> AsciiJSONResponse:
        return AsciiJSONResponse(svc.feature(project, feature))

    @api.get("/requests")
    def inbox(project: str | None = None) -> AsciiJSONResponse:
        return AsciiJSONResponse([r.model_dump(mode="json") for r in svc.inbox(project)])

    @api.get("/requests/{ref}")
    def request(ref: str) -> AsciiJSONResponse:
        return AsciiJSONResponse(svc.details(ref, with_files=True))

    # the decisions look the request up first: the answer carries its full id

    @api.post("/requests/{ref}/answer")
    def answer(ref: str, body: Answer) -> AsciiJSONResponse:
        rid = svc.get(ref).id
        return _decided(rid, svc.answer(rid, body.text, by=_BY, add_budget=body.add_budget))

    @api.post("/requests/{ref}/approve")
    def approve(ref: str, body: Note | None = None) -> AsciiJSONResponse:
        rid = svc.get(ref).id
        return _decided(rid, svc.approve(rid, body.note if body else "", by=_BY))

    @api.post("/requests/{ref}/dismiss")
    def dismiss(ref: str, body: Note | None = None) -> AsciiJSONResponse:
        rid = svc.get(ref).id
        svc.dismiss(rid, body.note if body else "", by=_BY)
        return _decided(rid)

    @api.get("/state")
    def state() -> AsciiJSONResponse:
        return AsciiJSONResponse(svc.state())

    @api.post("/pause")
    def pause() -> AsciiJSONResponse:
        svc.pause()
        return AsciiJSONResponse({"paused": True})

    @api.post("/resume")
    def resume() -> AsciiJSONResponse:
        svc.resume()
        return AsciiJSONResponse({"paused": False})

    return api
