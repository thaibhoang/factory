from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from factory.cost.config import LoopConfig
from factory.cost.loopdetect import Loop, LoopDetector, failure_lines, failure_signature
from factory.runners.fake import FakeTurn
from tests.cost.helpers import build, kinds
from tests.helpers import stage_job

_n = 0


def asst(*tools: tuple[str, dict[str, Any]], mid: str | None = None) -> dict[str, Any]:
    global _n
    _n += 1
    content = [{"type": "tool_use", "id": f"t{_n}", "name": n, "input": i} for n, i in tools]
    return {"type": "assistant", "message": {"id": mid or f"msg{_n}", "content": content}}


def result(text: str, error: bool = False) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": text, "is_error": error}]},
    }


def feed(events: list[dict[str, Any]], cap: int = 100, **cfg: Any) -> Loop | None:
    det = LoopDetector(LoopConfig(**cfg), cap)
    for e in events:
        loop = det.feed(e)
        if loop:
            return loop
    return None


READ = ("Read", {"file_path": "a.go"})
TEST = ("Bash", {"command": "go test ./..."})


def edit(n: int) -> tuple[str, dict[str, Any]]:
    return ("Edit", {"file_path": "a.go", "old_string": "x", "new_string": f"y{n}"})


def test_same_call_repeated_kills() -> None:
    loop = feed([asst(READ), asst(READ), asst(READ), asst(READ)])
    assert loop is not None and loop.rule == "same_call" and "Read" in loop.evidence


def test_same_call_with_new_edits_between_is_not_a_loop() -> None:
    events = []
    for i in range(6):
        events += [asst(edit(i)), asst(TEST)]
    assert feed(events) is None
    assert feed([asst(READ), asst(READ), asst(READ), asst(("Read", {"file_path": "b.go"}))]) is None


def test_identical_edit_repeated_is_a_loop() -> None:
    loop = feed([asst(edit(1)), asst(TEST), asst(edit(1)), asst(TEST), asst(edit(1)), asst(edit(1))])
    assert loop is not None and loop.rule == "same_call" and "Edit" in loop.evidence


def test_same_failure_signature_kills_with_volatile_parts_masked() -> None:
    fail = "FAIL example.com/otp 0.0{}s\n--- FAIL: TestX (0.00s) handler_test.go:12: want 1 got 2"
    events = []
    for i in range(3):
        events += [asst(edit(i)), result(fail.format(i), error=True)]
    loop = feed(events)
    assert loop is not None and loop.rule == "same_failure" and "TestX" in loop.evidence
    a = failure_signature("./a.go:12:3: undefined: x at 0x1f")
    assert a is not None and a == failure_signature("./a.go:40:7: undefined: x at 0xab")


@pytest.mark.parametrize(
    "out",
    [
        "--- FAIL: TestLogin (0.01s)",
        "FAILED tests/test_a.py::test_login - assert 1 == 2",
        "test auth::login ... FAILED",
        "src/a.ts(3,9): error TS2304: Cannot find name 'x'.",
        "error[E0425]: cannot find value `x` in this scope",
        "  ● Login > rejects a bad code",
    ],
)
def test_recognised_failures(out: str) -> None:
    assert failure_lines(out) and feed([result(out, True)] * 3) is not None


@pytest.mark.parametrize(
    "out", ["Exit code 1", "<tool_use_error>File does not exist.</tool_use_error>", "permission denied", ""]
)
def test_generic_errors_never_count(out: str) -> None:
    assert failure_signature(out) is None and feed([result(out, True)] * 5) is None


def test_different_failures_or_successes_do_not_kill() -> None:
    events = [
        result("FAIL TestA", True),
        result("FAIL TestB", True),
        result("ok", False),
        result("ok", False),
    ]
    events += [result("FAIL TestC", True), result("ok", False)]
    assert feed(events) is None


def test_no_edit_turns_after_first_edit() -> None:
    reads = [asst(("Read", {"file_path": f"f{i}.go"})) for i in range(15)]
    assert feed(reads) is None  # never edited: exploring is fine
    loop = feed([asst(edit(0)), *reads])
    assert loop is not None and loop.rule == "no_edit"
    assert feed([asst(edit(0)), *reads[:14], asst(edit(1)), *reads[:14]]) is None


def test_turn_cap_counts_distinct_messages() -> None:
    same_msg = [asst(("Read", {"file_path": f"f{i}"}), mid="m1") for i in range(5)]
    assert feed(same_msg, cap=2) is None  # one turn streamed as several events
    loop = feed([asst(("Read", {"file_path": f"f{i}"})) for i in range(3)], cap=2)
    assert loop is not None and loop.rule == "turn_cap"


def test_loop_kills_run_through_orchestrator(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    runner.add("dev", FakeTurn(text="never", events=[asst(TEST) for _ in range(10)]))
    res = orch.run_stage(stage_job("T-001-01", "dev"))
    assert res.next_role == "human"
    run = s.store.runs.get(res.run_id)
    assert run is not None and run["status"] == "killed" and run["kill_reason"].startswith("loop same_call")
    assert [d["rule"] for d in kinds(s, "loop.detected")] == ["same_call"]
    assert kinds(s, "run.killed") and kinds(s, "escalated")[-1]["cause"] == "no_handoff"
    gov_states = [h.__self__ for h in s.hooks._on_stream]  # type: ignore[attr-defined]
    assert all(not g.detectors for g in gov_states)  # per-run state dropped at run.finished


def test_loop_detector_can_be_disabled(tmp_path: Path) -> None:
    _, s, _ = build(tmp_path, cost={"loop": {"enabled": False}})
    assert not s.hooks.has_on_stream
