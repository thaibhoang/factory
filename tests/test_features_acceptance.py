"""Acceptance: the UI reads over a real stage run with the cost block (FEAT-002.AC17, AC18, AC20)."""

from __future__ import annotations

from pathlib import Path

from factory.human import HumanService
from tests.cost.helpers import build, turn


def test_reads_after_a_real_run_with_the_cost_block(tmp_path: Path) -> None:
    orch, s, fake = build(tmp_path, cost={"budget": {"global_day_usd": 10}})
    svc = HumanService(orch.cfg, s)
    fid, _ = svc.submit("demo", "build it")
    fake.add("ba", turn(fid, "ba", "human", "needs_human", usd=0.25), subject=fid)
    job = s.queue.lease("w", ["stage"], 600)
    assert job
    orch.run_stage(job)
    s.queue.complete(job.id)

    f = svc.feature("demo", fid)
    assert f["request"] == "build it"
    assert f["state"] == "waiting", f
    assert [(r["role"], r["status"], r["handoff_status"], r["cost_usd"]) for r in f["runs"]] == [
        ("ba", "ok", "needs_human", 0.25)
    ]
    assert f["cost_usd"] == 0.25 == svc.details(f["requests"][0]["id"])["cost_usd"]
    assert {"state", "cause", "reason", "answer"} <= set(f["requests"][0])
    assert f["stages"][0]["request"] == f["requests"][0]["id"]
    assert [x["feature"] for x in svc.features("demo")] == [fid]

    today = svc.state()["today"]
    assert (today["spent_usd"], today["limit_usd"]) == (0.25, 10.0), today
    assert today["day"]
