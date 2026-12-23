"""Round-2 review repros (reviews/cost/round-2.md), adopted as regression tests. Both failed on 0098c34."""

from __future__ import annotations

from typing import Any

from factory.cost.config import LoopConfig
from factory.cost.loopdetect import LoopDetector, failure_lines

_n = 0


def asst(name: str, inp: dict[str, Any]) -> dict[str, Any]:
    global _n
    _n += 1
    return {
        "type": "assistant",
        "message": {
            "id": f"m{_n}",
            "content": [{"type": "tool_use", "id": f"t{_n}", "name": name, "input": inp}],
        },
    }


def err(text: str) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": f"t{_n}", "content": text, "is_error": True}]
        },
    }


def go_fail(detail: str) -> str:
    return (
        f"--- FAIL: TestParse (0.00s)\n    parse_test.go:12: {detail}\nFAIL\n"
        "FAIL\texample.com/a/parse\t0.004s\nFAIL\n"
    )


# F2.1 — a dev making progress on one test (each run fails differently, new edit before each run) is killed:
# the signature is the failing test *name* only, the failure output is dropped.
def test_progress_on_one_failing_test_is_not_a_loop() -> None:
    det = LoopDetector(LoopConfig(), 100)
    details = [
        "panic: runtime error: invalid memory address or nil pointer dereference",
        "unexpected EOF while reading header",
        "got [a b], want [a b c]",
    ]
    loop = None
    for i, d in enumerate(details):
        for e in (
            asst("Edit", {"file_path": "parse.go", "old_string": "x", "new_string": f"v{i}"}),
            asst("Bash", {"command": "go test ./..."}),
            err(go_fail(d)),
        ):
            loop = loop or det.feed(e)
    assert loop is None, loop


# F2.2 — `^FAIL\s+(\S+)` crosses the newline after go's bare `FAIL` line: the package is lost.
def test_go_failing_package_is_captured() -> None:
    # directories are stripped by the coordinator's F2.1 decision: the package keeps its last element
    assert "parse" in failure_lines(go_fail("got 3, want 2"))
    assert "FAIL" not in failure_lines(go_fail("got 3, want 2"))
