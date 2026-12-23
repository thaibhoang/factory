"""Miner thresholds/window (FakeClock), idempotent proposals, plugin wiring and the `learn` CLI."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import cli as cli_mod
from factory import events as ev
from factory.ids import new_id
from factory.learning.miner import LearningConfig, Miner
from factory.learning.proposals import choose_kind
from factory.models import Event
from factory.store import Store
from factory.store.learning import LearningRepo
from tests.fakes import FakeClock, make_config, make_services

DAY = 86400.0
MSG = "error from os.Open is not checked"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store.open(tmp_path / "db.sqlite")
    yield s
    s.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def miner(store: Store, clock: FakeClock, tmp_path: Path, **cfg: Any) -> Miner:
    return Miner(LearningRepo(store.db), clock, LearningConfig(**cfg), tmp_path / "proposals")


def accepted(clock: FakeClock, subject: str, *findings: dict[str, Any], project: str = "demo") -> Event:
    return Event(
        id=new_id("E"),
        ts=clock.now(),
        kind=ev.HANDOFF_ACCEPTED,
        project=project,
        subject=subject,
        role="gate_code",
        data={"status": "changes_requested", "findings": list(findings)},
    )


def finding(
    fid: str, msg: str = MSG, at: str = "a.go:1", sev: str = "major", source: str = "gate"
) -> dict[str, Any]:
    return {"id": fid, "sev": sev, "ref": "", "at": at, "msg": msg, "source": source}


def test_threshold_needs_count_and_subjects(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    # three occurrences on ONE subject: not enough subjects
    for i in range(3):
        m.on_event(accepted(clock, "T-001-01", finding(f"T-001-01.F{i}", at=f"x.go:{i}")))
    assert m.repo.proposals() == []
    # a second subject brings it to 4 occurrences / 2 subjects → proposal
    m.on_event(
        accepted(clock, "T-002-01", finding("T-002-01.F1", msg="error from os.Open ignored", at="y.go:9"))
    )
    [p] = m.repo.proposals()
    assert (p.kind, p.status, p.occurrences, p.subjects) == ("lint_rule", "new", 4, 2)
    assert "errcheck" in p.patch
    text = Path(p.path).read_text()
    assert p.id in text and "T-002-01.F1" in text and "errcheck" in text


def test_two_occurrences_are_not_enough(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    m.mine(
        [
            accepted(clock, "T-001-01", finding("T-001-01.F1")),
            accepted(clock, "T-002-01", finding("T-002-01.F1")),
        ]
    )
    assert m.repo.proposals() == []
    assert m.mine([accepted(clock, "T-003-01", finding("T-003-01.F1"))])  # third → proposal


def test_same_finding_reported_every_round_counts_once(
    store: Store, clock: FakeClock, tmp_path: Path
) -> None:
    m = miner(store, clock, tmp_path)
    for _ in range(3):  # a gate re-lists the same open finding each round
        m.on_event(accepted(clock, "T-001-01", finding("T-001-01.F1")))
        m.on_event(accepted(clock, "T-002-01", finding("T-002-01.F1")))
    assert m.repo.proposals() == []
    assert [s.occurrences for s in m.repo.stats(clock.now() - timedelta(days=1))] == [2]


def test_window_excludes_old_occurrences(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    m.on_event(accepted(clock, "T-001-01", finding("T-001-01.F1")))
    m.on_event(accepted(clock, "T-002-01", finding("T-002-01.F1")))
    clock.advance(15 * DAY)  # both now outside the 14-day window
    m.on_event(accepted(clock, "T-003-01", finding("T-003-01.F1")))
    m.on_event(accepted(clock, "T-004-01", finding("T-004-01.F1")))
    assert m.repo.proposals() == [] and m.mine() == []
    m.on_event(accepted(clock, "T-005-01", finding("T-005-01.F1")))
    assert len(m.repo.proposals()) == 1


def test_window_boundary_and_custom_thresholds(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path, window_days=2, min_count=2, min_subjects=2)
    m.on_event(accepted(clock, "T-001-01", finding("T-001-01.F1")))
    clock.advance(2 * DAY - 1)  # still inside
    m.on_event(accepted(clock, "T-002-01", finding("T-002-01.F1")))
    assert len(m.repo.proposals()) == 1


def test_subjects_are_per_project(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    for i, project in enumerate(("a", "b", "c")):  # same subject id in three projects = three subjects
        m.on_event(accepted(clock, "T-001-01", finding(f"T-001-01.F{i}"), project=project))
    [p] = m.repo.proposals()
    assert p.subjects == 3


def test_proposals_idempotent(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    evs = [accepted(clock, f"T-00{i}-01", finding(f"T-00{i}-01.F1")) for i in range(1, 5)]
    assert len(m.mine(evs)) == 1
    assert m.mine(evs) == [] and m.mine() == []  # same events again: nothing new
    m.on_event(accepted(clock, "T-009-01", finding("T-009-01.F1")))
    assert len(m.repo.proposals()) == 1
    [p] = m.repo.proposals()
    assert m.repo.decide(p.id, "rejected", clock.now())
    m.on_event(accepted(clock, "T-010-01", finding("T-010-01.F1")))
    assert [x.status for x in m.repo.proposals()] == ["rejected"]  # not proposed again
    assert not m.repo.decide(p.id, "accepted", clock.now())  # already decided


def test_distinct_signatures_get_distinct_proposals(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    for i in range(1, 4):
        s = f"T-00{i}-01"
        m.on_event(
            accepted(
                clock,
                s,
                finding(f"{s}.F1"),
                finding(f"{s}.F2", msg="handler writes the body before the headers"),
            )
        )
    assert sorted(p.kind for p in m.repo.proposals()) == ["conv_rule", "lint_rule"]


def test_ignores_other_events_and_bad_findings(store: Store, clock: FakeClock, tmp_path: Path) -> None:
    m = miner(store, clock, tmp_path)
    e = accepted(clock, "T-001-01", finding("T-001-01.F1"))
    assert m.record(e.model_copy(update={"kind": ev.RUN_FINISHED})) == []
    assert m.record(e.model_copy(update={"data": {"findings": [{"msg": "no id"}, "junk"]}})) == []


@pytest.mark.parametrize(
    ("keywords", "sources", "kind"),
    [
        (["error", "open", "uncheck"], ["gate"], "lint_rule"),
        (["handler", "naming"], ["gate"], "lint_rule"),
        (["body", "handler", "header", "write"], ["gate"], "conv_rule"),
        (["miss", "test"], ["qa"], "prompt_note"),
        (["miss", "test"], ["verify"], "lint_rule"),
        (["age", "validate"], ["gate"], "conv_rule"),
    ],
)
def test_choose_kind(keywords: list[str], sources: list[str], kind: str) -> None:
    assert choose_kind(keywords, sources) == kind


def test_plugin_records_from_orchestrator_events(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["factory.learning"], learning={"min_count": 2, "min_subjects": 2})
    s = make_services(tmp_path, cfg)
    try:
        assert isinstance(s.clock, FakeClock)
        for subj in ("T-001-01", "T-002-01"):
            s.events.emit(accepted(s.clock, subj, finding(f"{subj}.F1")))
        [p] = LearningRepo(s.store.db).proposals()
        assert Path(p.path).parent == cfg.state_dir / "proposals" and Path(p.path).is_file()
    finally:
        s.store.close()


def test_learn_cli(tmp_path: Path) -> None:
    path = tmp_path / "factory.yaml"
    path.write_text(yaml.safe_dump({"state_dir": "./state", "plugins": ["factory.learning"]}))
    store = Store.open(tmp_path / "state" / "factory.db")
    clock = FakeClock(start=datetime.now(UTC))  # the CLI uses the system clock
    for i in range(1, 4):  # events written by earlier factory runs (no learning hook at the time)
        store.events.insert(
            accepted(clock, f"T-00{i}-01", finding(f"T-00{i}-01.F1", msg="missing tests", source="qa"))
        )
    store.close()
    cli_mod._mount_plugins(["--config", str(path)])
    run = CliRunner().invoke
    r = run(cli_mod.app, ["--config", str(path), "learning", "mine"])
    assert r.exit_code == 0 and "1 new proposal(s)" in r.output, r.output
    pid = r.output.split()[0]
    assert run(cli_mod.app, ["--config", str(path), "learning", "mine"]).output.strip() == "0 new proposal(s)"
    r = run(cli_mod.app, ["--config", str(path), "learning", "list", "--status", "new"])
    assert f"{pid} [new] prompt_note 3x/3 subjects" in r.output
    r = run(cli_mod.app, ["--config", str(path), "learning", "accept", pid])
    assert r.exit_code == 0 and "nothing was changed" in r.output and "role prompt" in r.output
    assert run(cli_mod.app, ["--config", str(path), "learning", "reject", pid]).exit_code == 1
    assert run(cli_mod.app, ["--config", str(path), "learning", "accept", "P-nope"]).exit_code == 2
