from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import factory.config
from factory.models import AgentResult, Event, ProjectRef, RunPlan, Usage
from factory.runners.fake import FakeTurn
from factory.store import Store
from factory.store.cost import CostRepo, RunCost
from factory.store.trace import TraceRepo
from factory.trace.cli import cli
from factory.trace.metrics import report
from factory.trace.transcript import summarize
from tests.cost.helpers import build, turn
from tests.helpers import ho, stage_job

FIXTURES = Path(__file__).parents[1] / "fixtures"
SNAPSHOT = Path(__file__).parent / "report_role.snapshot.json"
D1 = datetime(2026, 1, 1, 10, tzinfo=UTC)
D2 = datetime(2026, 1, 2, 10, tzinfo=UTC)

# run, role, subject, model, reported $, counted $, (in, out, cache_read, cache_write), started
RUNS: list[tuple[str, str, str, str, float, float, tuple[int, int, int, int], datetime]] = [
    ("R1", "dev", "T-001-01", "sonnet", 1.0, 1.0, (100, 10, 900, 0), D1),
    ("R2", "gate_code", "T-001-01", "sonnet", 0.5, 0.5, (200, 20, 0, 0), D1),
    ("R3", "dev", "T-001-02", "opus", 2.0, 2.0, (300, 30, 600, 100), D1),
    ("R4", "pm", "FEAT-001", "sonnet", 0.25, 0.25, (50, 5, 0, 0), D1),
    ("R5", "dev", "T-002-01", "haiku", 0.0, 0.1, (1000, 100, 0, 0), D2),  # usage estimated: priced
]
# kind, role, subject, data, day
EVENTS: list[tuple[str, str, str, dict[str, Any], datetime]] = [
    *[("run.planned", r[1], r[2], {}, r[7]) for r in RUNS],
    (
        "handoff.accepted",
        "dev",
        "T-001-01",
        {"status": "verify_failed", "findings": [{"id": "T-001-01.V1"}]},
        D1,
    ),
    ("handoff.accepted", "dev", "T-001-01", {"status": "ready_for_review", "findings": []}, D1),
    (
        "handoff.accepted",
        "gate_code",
        "T-001-01",
        {"status": "changes_requested", "findings": [{"id": "T-001-01.F1"}]},
        D1,
    ),
    (
        "handoff.accepted",
        "gate_code",
        "T-001-01",
        {"status": "changes_requested", "findings": [{"id": "T-001-01.F1"}]},
        D1,
    ),
    ("handoff.accepted", "dev", "T-001-02", {"status": "ready_for_review", "findings": []}, D1),
    ("handoff.accepted", "gate_code", "T-001-02", {"status": "approved", "findings": []}, D1),
    ("escalated", "pm", "FEAT-001", {"cause": "denied", "reason": "budget"}, D1),
    ("loop.detected", "dev", "T-001-02", {"rule": "same_call", "evidence": "x"}, D1),
    ("task.done", "qa", "T-001-01", {"acs": 2}, D1),
    ("task.done", "qa", "T-001-02", {"acs": 4}, D1),
]


def seed(store: Store) -> None:
    project = ProjectRef(name="demo", repo_path=Path("/r"))
    costs = CostRepo(store.db)
    for run_id, role, subject, model, reported, counted, (i, o, cr, cw), t in RUNS:
        plan = RunPlan(
            run_id=run_id,
            project=project,
            role=role,
            subject=subject,
            worktree=Path("/r"),
            model=model,
            max_turns=10,
            timeout_s=60,
        )
        store.runs.start(plan, job_id=None, started_at=t)
        usage = Usage(
            input_tokens=i,
            output_tokens=o,
            cache_read_tokens=cr,
            cache_write_tokens=cw,
            cost_usd=reported,
            num_turns=3,
        )
        store.runs.finish(run_id, AgentResult(status="ok", usage=usage), finished_at=t + timedelta(minutes=1))
        costs.record(
            RunCost(
                run_id,
                "demo",
                subject,
                None,
                role,
                model,
                t.date().isoformat(),
                t.isoformat(),
                reported,
                counted if reported == 0 else None,
                counted,
            )
        )
    for n, (kind, role, subject, data, t) in enumerate(EVENTS):
        store.events.insert(
            Event(
                id=f"E{n:03}",
                ts=t + timedelta(seconds=n),
                kind=kind,
                project="demo",
                subject=subject,
                role=role,
                run_id="R1" if n == 5 else None,
                data=data,
            )
        )


@pytest.fixture
def repo(tmp_path: Path) -> TraceRepo:
    store = Store.open(tmp_path / "f.db")
    seed(store)
    return TraceRepo(store.db)


def test_summarize_fixture_transcript_skips_bad_lines() -> None:
    s = summarize(FIXTURES / "stream.jsonl")
    assert s.turns == 3 and dict(s.tools) == {"Read": 1, "Bash": 1}
    assert s.tool_input_bytes > 0 and s.tool_result_bytes > 0


def test_recorder_stores_tool_summary_per_run(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    events = [
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "a"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "b"}},
                ],
            },
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "12345"}]}},
        {
            "type": "assistant",
            "message": {"id": "m2", "content": [{"type": "tool_use", "name": "Edit", "input": {}}]},
        },
    ]
    runner.add("dev", FakeTurn(text=ho("T-001-01", "dev", "gate_code", "ready_for_review"), events=events))
    res = orch.run_stage(stage_job("T-001-01", "dev"))
    t = TraceRepo(s.store.db).get(res.run_id)
    assert t is not None
    assert (t["turns"], t["tool_calls"], t["tools"]) == (2, 3, {"Edit": 1, "Read": 2})
    assert t["tool_result_bytes"] == 5 and t["tool_input_bytes"] == len('{"file_path": "a"}') * 2 + 2


def test_subagent_turns_are_not_turns(tmp_path: Path) -> None:
    lines = [
        {
            "type": "assistant",
            "message": {"id": "m1", "content": [{"type": "tool_use", "name": "Task", "input": {}}]},
        },
        {
            "type": "assistant",
            "parent_tool_use_id": "t1",
            "message": {"id": "s1", "content": [{"type": "tool_use", "name": "Read", "input": {}}]},
        },
    ]
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(x) + "\n" for x in lines))
    s = summarize(p)
    assert s.turns == 1 and dict(s.tools) == {"Task": 1, "Read": 1}


def test_first_pass_is_the_first_handoff_ever_not_in_the_window(repo: TraceRepo) -> None:
    repo.db.conn.execute(
        "INSERT INTO events(id, ts, kind, project, subject, role, data) VALUES"
        " ('E900', '2026-01-03T00:00:00+00:00', 'handoff.accepted', 'demo', 'T-001-01', 'gate_code',"
        ' \'{"status": "approved"}\')'
    )
    assert repo.metrics(since="2026-01-03")["first_pass_approval"] == {}  # T-001-01's first pass was earlier


def test_cost_groupings(repo: TraceRepo) -> None:
    def by(k: str, since: str = "") -> dict[Any, float]:
        return {r["key"]: r["cost_usd"] for r in repo.cost_by(k, since)}

    assert by("role") == {"dev": 3.1, "gate_code": 0.5, "pm": 0.25}
    assert by("feature") == {"FEAT-001": 3.75, "FEAT-002": 0.1}
    assert by("task") == {"T-001-01": 1.5, "T-001-02": 2.0, "T-002-01": 0.1, None: 0.25}
    assert by("model") == {"opus": 2.0, "sonnet": 1.75, "haiku": 0.1}
    assert by("day") == {"2026-01-01": 3.75, "2026-01-02": 0.1}
    assert by("role", "2026-01-02") == {"dev": 0.1}
    t = repo.totals()
    assert (t["runs"], t["cost_usd"], t["reported_usd"], t["computed_usd"]) == (5, 3.85, 3.75, 0.1)


def test_metrics_on_seeded_db(repo: TraceRepo) -> None:
    m = repo.metrics()
    assert m["first_pass_approval"] == {"gate_code": 0.5}
    assert m["mean_rounds_per_finding"] == 1.5  # V1 listed once, F1 twice
    assert m["escalation_rate"] == 0.2 and m["escalations_by_cause"] == {"denied": 1}
    assert m["verify_fail_rate"] == round(1 / 3, 4)
    assert m["loop_kills"] == {"same_call": 1}
    assert m["cache_read_ratio"] == round(1500 / 3250, 4)
    assert m["cost_per_ac"] == round(3.5 / 6, 6)
    assert m["tokens_per_run"] == {"p50": 1010, "p90": 1100, "p99": 1100}
    empty = repo.metrics(since="2027-01-01")
    assert empty["escalation_rate"] is None and empty["tokens_per_run"] == {
        "p50": None,
        "p90": None,
        "p99": None,
    }


def test_report_json_matches_snapshot(repo: TraceRepo) -> None:
    doc = json.loads(json.dumps(report(repo, "role"), sort_keys=True))
    # schema change → update the snapshot (and bump metrics.SCHEMA when a key changes)
    assert doc == json.loads(SNAPSHOT.read_text())
    with pytest.raises(ValueError, match="--by"):
        report(repo, "nope")


@pytest.fixture
def cli_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(yaml.safe_dump({"state_dir": str(tmp_path / "state"), "plugins": ["factory.trace"]}))
    (tmp_path / "state").mkdir()
    store = Store.open(tmp_path / "state" / "factory.db")
    seed(store)
    store.close()
    monkeypatch.setattr(factory.config, "_cli_path", str(cfg))  # what `factory --config` sets
    return cfg


def test_cli_report_run_export(cli_db: Path) -> None:
    r = CliRunner().invoke(cli, ["report", "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == json.loads(SNAPSHOT.read_text())
    r = CliRunner().invoke(cli, ["report", "--by", "feature"])
    assert r.exit_code == 0 and "FEAT-001" in r.output and "TOTAL" in r.output
    assert CliRunner().invoke(cli, ["report", "--by", "nope"]).exit_code == 2
    r = CliRunner().invoke(cli, ["run", "R1"])
    assert r.exit_code == 0 and "run.planned" not in r.output and "handoff.accepted" in r.output
    assert CliRunner().invoke(cli, ["run", "R404"]).exit_code == 1
    r = CliRunner().invoke(cli, ["export", "--since", "2026-01-02"])
    lines = [json.loads(x) for x in r.output.splitlines()]
    assert r.exit_code == 0 and [e["id"] for e in lines] == ["E004"]


def test_top_level_factory_report_delegates_to_trace(cli_db: Path) -> None:
    from factory.cli import app

    r = CliRunner().invoke(app, ["--config", str(cli_db), "report", "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == json.loads(SNAPSHOT.read_text())


def test_cost_per_ac_from_task_done_in_the_pipeline(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    runner.add("qa", turn("T-001-01", "qa", "pm", "done", usd=0.6))
    orch.run_stage(stage_job("T-001-01", "qa", acs=["T-001-01.AC1", "T-001-01.AC2"]))
    (done,) = [e.data for e in s.store.events.list(kind="task.done")]
    assert done["acs"] == 2
    assert TraceRepo(s.store.db).metrics()["cost_per_ac"] == 0.3
