"""Round-3 review probes (reviews/cost/round-3.md), adopted. F3.1, F3.2 and F3.4 now assert the fixed
behaviour, and an Edit is followed by its (successful) result, as in a real stream."""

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


def res(text: str, error: bool = True) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": f"t{_n}", "content": text, "is_error": error}]
        },
    }


def go_fail(pkg: str, msg: str = "got 3, want 2") -> str:
    return f"--- FAIL: TestGet (0.00s)\n    store_test.go:12: {msg}\nFAIL\nFAIL\t{pkg}\t0.004s\nFAIL\n"


def run(events: list[dict[str, Any]]) -> Any:
    det, loop = LoopDetector(LoopConfig(), 100), None
    for e in events:
        loop = loop or det.feed(e)
    return loop


# Dispute check: two packages with the same last element, same test name and same masked message
# collapse into one signature. It only matters with no edit in between (alternating a, b, a runs).
def test_same_basename_packages_collide_without_edit() -> None:
    assert failure_lines(go_fail("example.com/svc/a/store")) == failure_lines(
        go_fail("example.com/svc/b/store")
    )
    ev: list[dict[str, Any]] = []
    for i, p in enumerate(["example.com/svc/a/store", "example.com/svc/b/store", "example.com/svc/a/store"]):
        ev += [asst("Bash", {"command": f"go test ./{i}"}), res(go_fail(p))]
    loop = run(ev)
    assert loop is not None and loop.rule == "same_failure"  # a,a,b would have been 2+1 without stripping


def test_collision_is_reset_by_an_edit() -> None:
    ev: list[dict[str, Any]] = []
    for i, p in enumerate(["example.com/svc/a/store", "example.com/svc/b/store", "example.com/svc/a/store"]):
        ev += [
            asst("Edit", {"file_path": "s.go", "old_string": "x", "new_string": f"v{i}"}),
            res("ok", False),
            asst("Bash", {"command": "go test ./..."}),
            res(go_fail(p)),
        ]
    assert run(ev) is None


# F3.1 fixed: a change made with Bash (sed -i / go get / heredoc) that succeeded resets the counter.
def test_bash_edit_resets_the_counter() -> None:
    ev: list[dict[str, Any]] = []
    for i, got in enumerate([3, 2, 1]):
        ev += [
            asst("Bash", {"command": f"sed -i 's/n := {i}/n := {i + 1}/' store.go"}),
            res("", False),
            asst("Bash", {"command": "go test ./..."}),
            res(go_fail("example.com/a/store", f"got {got}, want 0")),
        ]
    assert run(ev) is None


# F3.2 fixed: a failed Edit attempt (is_error result) does not clear the failure counter.
def test_failed_edit_attempt_clears_counter() -> None:
    ev: list[dict[str, Any]] = []
    for i in range(6):
        ev += [
            asst("Edit", {"file_path": "s.go", "old_string": f"nope{i}", "new_string": "y"}),
            res("<tool_use_error>String to replace not found in file.</tool_use_error>"),
            asst("Bash", {"command": "go test ./..."}),
            res(go_fail("example.com/a/store")),
        ]
    loop = run(ev)
    assert loop is not None and loop.rule == "same_failure"  # same failure 3x, no file changed


# F3.4 fixed: only the directories before `::` are stripped; the file, function and param id stay.
def test_pytest_param_id_with_slash() -> None:
    assert failure_lines("FAILED tests/test_r.py::test_route[/api/users] - assert 404 == 200") == [
        "test_r.py::test_route[/api/users] assert # == #"
    ]
