"""Vietnamese findings, near-duplicates, themes and lessons from humans."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from factory import cli as cli_mod
from factory import events as ev
from factory.ids import new_id
from factory.learning.signatures import keywords, signature, similarity
from factory.learning.themes import THEMES, theme_of
from factory.models import Event
from factory.store import Store
from tests.fakes import FakeClock
from tests.learning.test_miner import accepted, clock, finding, miner, store  # noqa: F401


def test_vietnamese_words_stay_whole() -> None:
    assert "nghĩa" in " ".join(keywords("Ý nghĩa của ngưỡng cảnh báo"))
    want = ("giá", "mã", "undefin")
    assert keywords("Chưa định nghĩa giá của mã") == keywords("Giá của mã không được nêu") == want
    assert keywords("thie\u0302\u0301u test") == keywords("thiếu test")  # composed and decomposed accents


def test_similarity_needs_the_same_place_and_enough_words() -> None:
    def key(msg: str, at: str = "a.md", sev: str = "major") -> str:
        return signature({"sev": sev, "at": at, "msg": msg}).key

    one, two = "limit of the history list undefined", "history list limit undefined response"
    assert similarity(key(one), key(two)) >= 0.6
    assert similarity(key(one), key(two, at="a.go")) == 0
    assert similarity(key(one), key(two, sev="minor")) == 0
    assert similarity(key("unused import"), key("unused variable")) == 0
    assert similarity(key(""), key("")) == 0


@pytest.mark.parametrize(
    ("msg", "want"),
    [
        (
            "tests/test_x.py:38: assertions in this test file dropped from 31 to 27 (restore them)",
            "check_weakened",
        ),
        ("new skip marker `t.Skip(...)` (remove it)", "check_weakened"),
        ("Hook chặn T-01; please include the task text in the context pack", "agent_context"),
        ("Đã gọi thử nguồn thật: không hàng nào có trường này, fixture viết tay", "real_source"),
        ("Thiếu AC: lỗi DB trả 500 (dashboard.go:427 đang nuốt lỗi)", "failure_path"),
        ("Test thiếu giá cho AC3 không thuộc task nào, không có test", "missing_test"),
        ("PUT thay toàn bộ hay một phần chưa rõ", "undefined_rule"),
        ("ALERT_CHECK_INTERVAL không được truyền vào container alert", "config_wiring"),
        ("rename the variable", None),
    ],
)
def test_theme_of(msg: str, want: str | None) -> None:
    t = theme_of(msg)
    assert (t.name if t else None) == want


def test_near_duplicates_share_a_signature(store: Store, clock: FakeClock, tmp_path: Path) -> None:  # noqa: F811
    m = miner(store, clock, tmp_path)
    msgs = [
        "handler writes the response body before the headers",
        "the handler writes response headers after the body",
        "handler writes body before response headers are set",
    ]
    for i, msg in enumerate(msgs, 1):
        m.on_event(accepted(clock, f"T-00{i}-01", finding(f"T-00{i}-01.F1", msg=msg)))
    [p] = m.repo.proposals()
    assert (p.occurrences, p.subjects) == (3, 3)


def test_theme_proposal_when_no_two_are_worded_alike(
    store: Store,  # noqa: F811
    clock: FakeClock,  # noqa: F811
    tmp_path: Path,
) -> None:
    m = miner(store, clock, tmp_path)
    msgs = [
        "PUT toàn bộ hay một phần chưa rõ",
        "Không nêu chỉ số nào có 252 phiên",
        "limit > 100: cắt hay 400 chưa ghi",
    ]
    for i, msg in enumerate(msgs, 1):
        assert m.repo.proposals() == []
        m.on_event(accepted(clock, f"FEAT-00{i}", finding(f"FEAT-00{i}.F1", msg=msg, at="docs/a.md:1")))
    [p] = m.repo.proposals()
    assert (p.kind, p.occurrences, p.subjects) == ("prompt_note", 3, 3)
    assert "prompts/ba.md" in p.patch and "undefined_rule" in Path(p.path).read_text()
    m.on_event(accepted(clock, "FEAT-009", finding("FEAT-009.F1", msg="thứ tự chưa rõ", at="docs/a.md:1")))
    assert len(m.repo.proposals()) == 1 and m.mine() == []  # once per theme


def _answered(store: Store, clock: FakeClock, subject: str, cause: str, answer: str) -> Event:  # noqa: F811
    rid = new_id("Q", clock.now())
    with store.db.tx() as c:
        c.execute(
            "INSERT INTO human_requests(id, project, subject, role, cause, reason, data, state, created_at,"
            " answer) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rid, "demo", subject, "ba", cause, "why", "{}", "answered", "2026-01-01", answer),
        )
    data = {"request": rid, "cause": cause}
    return Event(
        id=new_id("E"), ts=clock.now(), kind=ev.HUMAN_ANSWERED, project="demo", subject=subject, data=data
    )


def test_human_answers_teach_and_count_double(store: Store, clock: FakeClock, tmp_path: Path) -> None:  # noqa: F811
    m = miner(store, clock, tmp_path)
    m.on_event(_answered(store, clock, "FEAT-001", "approve_spec", "đã gọi thử nguồn thật, fixture sai"))
    assert m.repo.proposals() == []  # one subject only
    m.on_event(accepted(clock, "FEAT-002", finding("FEAT-002.F1", msg="Real run gave 0, not investigated")))
    [p] = m.repo.proposals()
    assert (p.occurrences, p.subjects) == (2, 2) and "real_source" in p.title


def test_answers_about_budget_teach_nothing(store: Store, clock: FakeClock, tmp_path: Path) -> None:  # noqa: F811
    m = miner(store, clock, tmp_path)
    m.on_event(_answered(store, clock, "FEAT-001", "denied", "nguồn thật"))
    assert m.repo.occurrences() == []


def test_mine_moves_old_rows_to_todays_signatures(store: Store, clock: FakeClock, tmp_path: Path) -> None:  # noqa: F811
    m = miner(store, clock, tmp_path)
    m.on_event(accepted(clock, "FEAT-001", finding("FEAT-001.F1", msg="Ý nghĩa ngưỡng", at="a.md")))
    [o] = m.repo.occurrences()
    m.repo.resign(o, "0ldsignature", "major|docs|*.md|ngh")
    m.mine()
    assert m.repo.occurrences() == [o]


def test_patterns_are_lower_case() -> None:
    assert all(t.pattern.pattern == t.pattern.pattern.lower() for t in THEMES)


def test_note_cli(tmp_path: Path) -> None:
    path = tmp_path / "factory.yaml"
    path.write_text(yaml.safe_dump({"state_dir": "./state", "plugins": ["factory.learning"]}))
    cli_mod._mount_plugins(["--config", str(path)])

    def run(*args: str) -> Any:
        return CliRunner().invoke(cli_mod.app, ["--config", str(path), "learning", *args])

    assert run("note", "demo", "FEAT-001", " ").exit_code == 2
    r = run("note", "demo", "FEAT-001", "fixture is not a real response", "--at", "tests/x.json:3")
    assert r.exit_code == 0 and r.output.strip() == "noted", r.output
    r = run("note", "demo", "FEAT-002", "never tried against the real source")
    assert "prompt_note" in r.output
    s = Store.open(tmp_path / "state" / "factory.db")
    assert [e.ts <= datetime.now(UTC) for e in s.events.list()] == []  # notes are not events
    s.close()
