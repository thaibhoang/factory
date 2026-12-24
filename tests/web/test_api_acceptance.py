"""Acceptance over HTTP with real stage runs and the cost block (FEAT-002.AC11, AC13, AC15, AC18-AC21)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from factory.human import HumanService
from factory.orchestrator import Orchestrator
from factory.runners.fake import FakeRunner
from factory.web.app import create_app
from factory.web.auth import Auth
from tests.cost.helpers import PLUGINS, turn
from tests.fakes import make_config, make_services
from tests.web.conftest import BASE, PASSWORD


def test_submit_run_answer_and_read_over_http(tmp_path: Path) -> None:
    cfg = make_config(
        tmp_path,
        queue={"kind": "sqlite", "worktrees": False},
        plugins=[*PLUGINS, "factory.queue"],
        cost={"budget": {"global_day_usd": 10}},
    )
    s = make_services(tmp_path, cfg)
    orch = Orchestrator(cfg, s)
    fake = s.runner
    assert isinstance(fake, FakeRunner)
    svc = HumanService(cfg, s)
    auth = Auth(s.store.db, s.clock)
    auth.set_password(PASSWORD)
    c = TestClient(create_app(svc, auth, host="127.0.0.1"), base_url=BASE, headers={"Origin": BASE})
    assert c.post("/api/login", json={"password": PASSWORD}).status_code == 200

    body = {"key": "k1", "request": "build it"}
    fid = c.post("/api/projects/demo/features", json=body).json()["feature"]
    fake.add("ba", turn(fid, "ba", "human", "needs_human", usd=0.25), subject=fid)
    job = s.queue.lease("w", ["stage"], 600)
    assert job
    assert c.get("/api/state").json()["running"] == [
        {"project": "demo", "subject": fid, "role": "ba", "job": job.id}
    ]
    assert c.post("/api/pause").status_code == 200  # a running job finishes
    orch.run_stage(job)
    s.queue.complete(job.id)

    f = c.get(f"/api/projects/demo/features/{fid}").json()
    assert (f["state"], f["request"], f["cost_usd"]) == ("waiting", "build it", 0.25)
    (run,) = f["runs"]
    assert (run["role"], run["status"], run["handoff_status"], run["cost_usd"]) == (
        "ba", "ok", "needs_human", 0.25,
    )  # fmt: skip
    (request,) = c.get("/api/requests").json()
    assert c.get(f"/api/requests/{request['id']}").json()["cost_usd"] == 0.25
    today = c.get("/api/state").json()["today"]
    assert (today["spent_usd"], today["limit_usd"]) == (0.25, 10.0)

    got = c.post(f"/api/requests/{request['id']}/answer", json={"text": "go on"}).json()
    assert got["role"] == "ba" and got["job"]
    assert s.queue.lease("w", ["stage"], 600) is None  # still paused
    assert c.post("/api/resume").status_code == 200
    resumed = s.queue.lease("w", ["stage"], 600)
    assert resumed and resumed.id == got["job"]
