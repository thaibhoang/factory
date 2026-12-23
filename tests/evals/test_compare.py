"""Regression detection table: pass→fail, cost +20%, missing tasks, overall rates."""

from __future__ import annotations

import json

import pytest

from factory.evals.compare import compare
from factory.evals.result import EvalResult


def r(task: str, passed: bool = True, cost: float = 1.0, rounds: int = 3) -> EvalResult:
    return EvalResult(
        task_id=task, passed=passed, outcome="done" if passed else "human", cost_usd=cost, rounds=rounds
    )


@pytest.mark.parametrize(
    ("a", "b", "want"),
    [
        (r("t"), r("t"), []),
        (r("t"), r("t", passed=False), ["t: pass→fail", "overall: pass rate 100%→0%"]),
        (r("t", passed=False), r("t"), []),  # fail→pass is an improvement
        (r("t", passed=False), r("t", passed=False), []),
        (r("t", cost=1.0), r("t", cost=1.2), []),  # exactly +20% is tolerated
        (r("t", cost=1.0), r("t", cost=1.21), ["t: cost +21%", "overall: cost +21% on tasks both pass"]),
        (r("t", cost=1.0), r("t", cost=0.5), []),
        (r("t", cost=0.0), r("t", cost=5.0), []),  # no baseline cost (fake runs): no ratio
        (
            r("t", cost=1.0),
            r("t", passed=False, cost=2.0),
            ["t: pass→fail", "overall: pass rate 100%→0%"],  # cost is compared only where both pass
        ),
        (r("t", passed=False, cost=0.1), r("t", cost=0.5), []),  # fixing a task may cost more
    ],
)
def test_single_task_regressions(a: EvalResult, b: EvalResult, want: list[str]) -> None:
    assert compare([a], [b]).regressions == want


def test_missing_and_new_tasks() -> None:
    c = compare([r("x"), r("y")], [r("y"), r("z")])
    assert c.regressions == ["x: missing in B"]  # a task new in B is not a regression
    assert [t.task_id for t in c.tasks] == ["x", "y", "z"]
    assert c.tasks[2].a is None and c.tasks[2].b is not None


def test_overall_cost_regression_without_task_regression() -> None:
    a = [r("a", cost=1.0), r("b", cost=1.0)]
    assert compare(a, [r("a", cost=1.19), r("b", cost=1.19)]).regressions == []
    # a task with no baseline cost has no ratio, but it still counts in the overall cost
    a = [r("a", cost=0.0), r("b", cost=1.0)]
    assert compare(a, [r("a", cost=0.5), r("b", cost=1.1)]).regressions == [
        "overall: cost +60% on tasks both pass"
    ]


def test_summary_and_outputs() -> None:
    c = compare(
        [r("a"), r("b", passed=False, cost=2.0, rounds=5)],
        [r("a", cost=0.5), r("b", cost=1.0)],
        "base",
        "cand",
    )
    assert (c.a.passed, c.a.tasks, c.a.cost_usd, c.a.rounds) == (1, 2, 3.0, 8)
    assert c.b.pass_rate == 1.0 and c.regressions == []
    md = c.to_markdown()
    assert "| b | FAIL $2.00 r5 | pass $1.00 r3 |  |" in md
    assert "pass 1/2 (50%)" in md and "Regressions: none" in md
    data = json.loads(c.to_json())
    assert data["a"]["label"] == "base" and data["b"]["pass_rate"] == 1.0
    assert data["tasks"][1]["a"]["passed"] is False and data["regressions"] == []
