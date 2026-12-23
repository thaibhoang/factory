from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from factory.cost.config import LoopConfig
from factory.cost.loopdetect import Loop, LoopDetector, failure_lines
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


def go_fail(msg: str, path: str = "/w/a") -> str:
    took = f"0.0{len(msg) % 9}s"  # timings differ between runs
    return f"--- FAIL: TestParse ({took})\n    parse_test.go:12: {msg}\nFAIL\nFAIL\t{path}/parse\t0.004s\n"


GOT = "got [a b], want [a b c]"


@pytest.mark.parametrize(
    ("outputs", "edit_between", "killed"),
    [
        ([go_fail(GOT)] * 3, False, True),  # stuck: same failure, nothing changed
        ([go_fail(GOT)] * 3, True, False),  # a hard test being worked on: each run follows an edit
        ([go_fail(GOT), go_fail(GOT, "/tmp/x/y"), go_fail(GOT.replace("b c", "b"))], False, False),
        (
            [go_fail("got 3, want 2"), go_fail("got 7, want 2"), go_fail("got 9, want 2")],
            False,
            True,
        ),  # masked
        ([go_fail(GOT, "/w/a"), go_fail(GOT, "/other/root/a"), go_fail(GOT, "/w/a")], False, True),  # dirs
        (["FAILED t/test_a.py::test_x - assert 1 == 2"] * 3, False, True),
        (
            ["FAILED t/test_a.py::test_x - assert 1 == 2"] * 2 + ["FAILED t/test_a.py::test_x - KeyError"],
            False,
            False,
        ),
        (["./a.go:12:3: undefined: x"] * 2 + ["./a.go:40:7: undefined: x"], False, True),
        (["./a.go:12:3: undefined: x"] * 3, True, False),
    ],
)
def test_same_failure_means_stuck(outputs: list[str], edit_between: bool, killed: bool) -> None:
    events: list[dict[str, Any]] = []
    for i, out in enumerate(outputs):
        if edit_between:
            events.append(asst(edit(i)))
        events += [asst(("Bash", {"command": f"go test ./... -count={i}"})), result(out, error=True)]
    loop = feed(events)
    assert (loop is not None and loop.rule == "same_failure") is killed, loop


def test_failure_lines_keep_names_and_messages() -> None:
    lines = failure_lines(go_fail("got 3, want 2"))
    assert lines == ["TestParse", "got #, want #", "parse"]
    assert failure_lines("FAILED tests/test_a.py::test_x - assert 1 == 2") == [
        "test_a.py::test_x assert # == #"
    ]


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
    assert failure_lines(out) == [] and feed([result(out, True)] * 5) is None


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
