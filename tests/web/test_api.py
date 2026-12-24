"""The endpoints behind the session, over the real service (FEAT-002.AC11-AC21)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from factory import events as ev
from factory.human import HumanService
from factory.models import Event, HumanRequest, Job
from factory.queue.sqlite import SqliteQueue
from factory.store.human import SPEC_CAUSE
from factory.web.app import create_app
from factory.web.auth import Auth
from tests.fakes import FakeGit, FakeProc, make_config, make_services
from tests.web.conftest import BASE, PASSWORD


@pytest.fixture
def git() -> FakeGit:
    return FakeGit()


@pytest.fixture
def proc() -> FakeProc:
    return FakeProc()


@pytest.fixture
def svc(tmp_path: Path, git: FakeGit, proc: FakeProc) -> Iterator[HumanService]:
    cfg = make_config(tmp_path, queue={"kind": "sqlite", "worktrees": False}, plugins=["factory.queue"])
    s = make_services(tmp_path, cfg, git=git, proc=proc)
    yield HumanService(cfg, s)
    s.store.close()


@pytest.fixture
def client(svc: HumanService) -> TestClient:
    auth = Auth(svc.s.store.db, svc.s.clock)
    auth.set_password(PASSWORD)
    c = TestClient(create_app(svc, auth, host="127.0.0.1"), base_url=BASE, headers={"Origin": BASE})
    assert c.post("/api/login", json={"password": PASSWORD}).status_code == 200
    return c


def ask(
    svc: HumanService, cause: str = "needs_human", *, eid: str = "E0001", job_id: str = "J1", **data: Any
) -> HumanRequest:
    svc.repo.open_from_event(
        Event(
            id=eid,
            ts=svc.s.clock.now(),
            kind=ev.ESCALATED,
            project="demo",
            subject="FEAT-001",
            role="ba",
            job_id=job_id,
            data={"cause": cause, **data},
        )
    )
    return svc.get("Q" + eid.removeprefix("E"))


def jobs(svc: HumanService) -> list[Job]:
    assert isinstance(svc.s.queue, SqliteQueue)
    return svc.s.queue.live()


def submit(client: TestClient, project: str = "demo", request: str = "build it", key: str = "k1") -> Any:
    return client.post(f"/api/projects/{project}/features", json={"key": key, "request": request})


def fails(response: Any, status: int, code: str) -> str:
    assert (response.status_code, response.json()["error"]["code"]) == (status, code), response.text
    return str(response.json()["error"]["message"])


def test_projects_and_submit_once(client: TestClient, svc: HumanService) -> None:
    assert client.get("/api/projects").json() == svc.projects() == ["demo"]
    r = submit(client)
    assert (r.status_code, r.json()) == (201, {"feature": "FEAT-001"})
    again = submit(client)
    assert (again.status_code, again.json()) == (201, r.json())
    (job,) = jobs(svc)
    assert (job.subject, job.role, job.payload["instructions"]) == ("FEAT-001", "ba", "build it")

    fails(submit(client, request="other"), 409, "key_conflict")
    fails(submit(client, request="  ", key="k2"), 422, "invalid")
    assert "unknown project" in fails(submit(client, project="x", key="k3"), 404, "not_found")
    assert len(jobs(svc)) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"request": "build it"},
        {"key": "", "request": "build it"},
        {"key": "k" * 201, "request": "build it"},
        {"key": "k", "request": "build it", "priority": 1},
        {"key": "k", "request": "\ud800"},
        {"key": "\ud800", "request": "build it"},
    ],
)
def test_bad_submit(client: TestClient, svc: HumanService, body: dict[str, Any]) -> None:
    raw = json.dumps(body).encode("ascii")  # the client itself cannot encode a lone surrogate
    headers = {"Content-Type": "application/json"}
    fails(client.post("/api/projects/demo/features", content=raw, headers=headers), 422, "invalid")
    assert jobs(svc) == []


def test_unreadable_repo_shows_no_path(client: TestClient, svc: HumanService, proc: FakeProc) -> None:
    proc.on(["git"], exit_code=128, stderr="not a git repository")
    message = fails(submit(client), 500, "internal")
    assert str(svc.cfg.project("demo").repo_path) not in message


def test_features_and_timeline(client: TestClient, svc: HumanService) -> None:
    submit(client)
    got = client.get("/api/projects/demo/features")
    assert got.status_code == 200 and got.json() == svc.features("demo")
    assert got.json()[0]["state"] == "queued"
    one = client.get("/api/projects/demo/features/FEAT-001")
    assert one.status_code == 200 and one.json() == svc.feature("demo", "FEAT-001")
    fails(client.get("/api/projects/x/features"), 404, "not_found")
    fails(client.get("/api/projects/demo/features/FEAT-009"), 404, "not_found")


def test_inbox_and_request(client: TestClient, svc: HumanService) -> None:
    r = ask(svc, questions=["which? \ud800"])  # agent text may hold lone surrogates
    for url in ("/api/requests", "/api/requests?project=demo"):
        got = client.get(url)
        assert got.status_code == 200
        assert got.json() == [x.model_dump(mode="json") for x in svc.inbox("demo")]
    assert client.get("/api/requests?project=x").json() == []
    got = client.get(f"/api/requests/{r.id}")
    assert got.status_code == 200 and got.json() == svc.details(r.id, with_files=True)
    assert got.json()["review"] is None
    fails(client.get("/api/requests/Qnope"), 404, "not_found")


def test_request_with_the_spec_text(
    client: TestClient, svc: HumanService, git: FakeGit, tmp_path: Path
) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "spec.md").write_text("# spec")
    git.changed[str(wt)] = ["spec.md"]
    job = svc.s.queue.enqueue(
        Job(id="", project="demo", subject="FEAT-001", role="ba", payload={"worktree": str(wt)})
    )
    r = ask(svc, SPEC_CAUSE, job_id=job.id)
    got = client.get(f"/api/requests/{r.id}").json()
    assert got["review"] == {"files": [{"path": "spec.md", "text": "# spec", "reason": None}], "error": None}


def test_answer(client: TestClient, svc: HumanService) -> None:
    r = ask(svc)
    url = f"/api/requests/{r.id}/answer"
    fails(client.post(url, json={}), 422, "invalid")  # the service needs a text here
    for budget in ("0", "-1", "NaN", "Infinity", '"5"'):
        raw = f'{{"text": "go", "add_budget": {budget}}}'
        fails(client.post(url, content=raw, headers={"Content-Type": "application/json"}), 422, "invalid")
    assert svc.get(r.id).state == "open" and jobs(svc) == []

    got = client.post(url, json={"text": "go on", "add_budget": 5})
    (job,) = jobs(svc)
    assert (got.status_code, got.json()) == (200, {"request": r.id, "role": "ba", "job": job.id})
    closed = svc.get(r.id)
    assert (closed.state, closed.answer, closed.closed_by) == ("answered", "go on", "web")
    assert svc.s.store.db.query("SELECT COUNT(*) AS n FROM budget_grants")[0]["n"] == 1

    again = client.post(url, json={"text": "no"})
    fails(again, 409, "already_closed")
    assert again.json()["error"]["data"] == closed.model_dump(
        mode="json", include={"state", "answer", "closed_by", "closed_at"}
    )
    fails(client.post(f"/api/requests/{r.id}/approve"), 409, "already_closed")
    fails(client.post(f"/api/requests/{r.id}/dismiss"), 409, "already_closed")
    fails(client.post("/api/requests/Qnope/answer", json={"text": "x"}), 404, "not_found")
    assert len(jobs(svc)) == 1


@pytest.mark.parametrize(("body", "note"), [(None, ""), ({}, ""), ({"note": "fine"}, "fine")])
def test_approve(client: TestClient, svc: HumanService, body: dict[str, str] | None, note: str) -> None:
    r = ask(svc, SPEC_CAUSE)
    got = client.post(f"/api/requests/{r.id}/approve", json=body)
    (job,) = jobs(svc)
    assert got.json() == {"request": r.id, "role": "pm", "job": job.id}
    assert (svc.get(r.id).state, svc.get(r.id).answer) == ("approved", note)


def test_approve_needs_a_spec(client: TestClient, svc: HumanService) -> None:
    r = ask(svc)
    assert "not a spec" in fails(client.post(f"/api/requests/{r.id}/approve"), 422, "invalid")
    assert svc.get(r.id).state == "open" and jobs(svc) == []


def test_dismiss(client: TestClient, svc: HumanService) -> None:
    r = ask(svc)
    got = client.post(f"/api/requests/{r.id[-4:]}/dismiss", json={"note": "by hand"})
    assert got.json() == {"request": r.id, "role": None, "job": None}
    assert (svc.get(r.id).state, svc.get(r.id).answer) == ("dismissed", "by hand")
    assert jobs(svc) == []


def test_state_pause_resume(client: TestClient, svc: HumanService) -> None:
    assert client.get("/api/state").json() == svc.state()
    for action, paused in (("pause", True), ("pause", True), ("resume", False), ("resume", False)):
        got = client.post(f"/api/{action}")
        assert (got.status_code, got.json()) == (200, {"paused": paused})
        assert client.get("/api/state").json()["paused"] is paused


def test_submit_approve_pause(client: TestClient, svc: HumanService) -> None:
    fid = submit(client).json()["feature"]
    assert isinstance(svc.s.queue, SqliteQueue)
    leased = svc.s.queue.lease("w", ["stage"], 600)
    assert leased
    svc.s.queue.complete(leased.id, owner="w")
    r = ask(svc, SPEC_CAUSE, job_id=leased.id)
    assert client.get("/api/projects/demo/features").json()[0]["state"] == "waiting"
    assert client.post(f"/api/requests/{r.id}/approve").status_code == 200
    assert client.post("/api/pause").status_code == 200
    assert svc.s.queue.lease("w", ["stage"], 600) is None
    state = client.get("/api/state").json()
    assert state["paused"] and state["jobs"] == {"queued": 1, "running": 0}
    assert client.get(f"/api/projects/demo/features/{fid}").json()["state"] == "queued"
