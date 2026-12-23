"""Variant A vs B on the same suite: pass rate, cost, rounds; flags regressions (pass→fail, cost +20%)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field

from factory.evals.result import EvalResult

COST_REGRESSION = 0.20  # B costs more than A by more than this fraction (tasks both variants pass)


@dataclass(frozen=True)
class TaskDiff:
    task_id: str
    a: EvalResult | None
    b: EvalResult | None
    regressions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Summary:
    tasks: int
    passed: int
    cost_usd: float
    rounds: int

    @property
    def pass_rate(self) -> float:
        return self.passed / self.tasks if self.tasks else 0.0


@dataclass(frozen=True)
class Comparison:
    a_label: str
    b_label: str
    tasks: list[TaskDiff]
    a: Summary
    b: Summary
    regressions: list[str]  # "<task>: <reason>", plus overall ones

    def to_json(self) -> str:
        def res(r: EvalResult | None) -> dict[str, object] | None:
            return (
                None
                if r is None
                else r.model_dump(include={"passed", "outcome", "cost_usd", "rounds", "tokens"})
            )

        data = {
            "a": {"label": self.a_label, **asdict(self.a), "pass_rate": self.a.pass_rate},
            "b": {"label": self.b_label, **asdict(self.b), "pass_rate": self.b.pass_rate},
            "tasks": [
                {"task": t.task_id, "a": res(t.a), "b": res(t.b), "regressions": t.regressions}
                for t in self.tasks
            ],
            "regressions": self.regressions,
        }
        return json.dumps(data, indent=2)

    def to_markdown(self) -> str:
        def cell(r: EvalResult | None) -> str:
            return "—" if r is None else f"{'pass' if r.passed else 'FAIL'} ${r.cost_usd:.2f} r{r.rounds}"

        lines = [
            f"| task | {self.a_label} | {self.b_label} | regression |",
            "|---|---|---|---|",
            *(
                f"| {t.task_id} | {cell(t.a)} | {cell(t.b)} | {'; '.join(t.regressions)} |"
                for t in self.tasks
            ),
        ]
        for label, s in ((self.a_label, self.a), (self.b_label, self.b)):
            lines.append(
                f"| **{label}** | pass {s.passed}/{s.tasks} ({s.pass_rate:.0%}) | ${s.cost_usd:.2f}"
                f" | rounds {s.rounds} |"
            )
        lines.append("")
        lines.append("Regressions: " + ("; ".join(self.regressions) if self.regressions else "none"))
        return "\n".join(lines)


def _summary(rs: list[EvalResult]) -> Summary:
    return Summary(
        tasks=len(rs),
        passed=sum(r.passed for r in rs),
        cost_usd=round(sum(r.cost_usd for r in rs), 6),
        rounds=sum(r.rounds for r in rs),
    )


def _cost_up(a: float, b: float) -> bool:
    return a > 0 and b > a * (1 + COST_REGRESSION)


def compare(a: list[EvalResult], b: list[EvalResult], a_label: str = "A", b_label: str = "B") -> Comparison:
    by_a = {r.task_id: r for r in a}
    by_b = {r.task_id: r for r in b}
    diffs = []
    regressions = []
    for tid in sorted(by_a.keys() | by_b.keys()):
        ra, rb = by_a.get(tid), by_b.get(tid)
        reasons = []
        if ra is not None and rb is None:
            reasons.append("missing in B")
        if ra is not None and rb is not None:
            if ra.passed and not rb.passed:
                reasons.append("pass→fail")
            if ra.passed and rb.passed and _cost_up(ra.cost_usd, rb.cost_usd):  # fixing a task may cost more
                reasons.append(f"cost +{(rb.cost_usd / ra.cost_usd - 1):.0%}")
        diffs.append(TaskDiff(tid, ra, rb, reasons))
        regressions += [f"{tid}: {r}" for r in reasons]
    common = by_a.keys() & by_b.keys()
    sa = _summary([by_a[t] for t in sorted(common)])
    sb = _summary([by_b[t] for t in sorted(common)])
    if sb.pass_rate < sa.pass_rate:
        regressions.append(f"overall: pass rate {sa.pass_rate:.0%}→{sb.pass_rate:.0%}")
    both = sorted(t for t in common if by_a[t].passed and by_b[t].passed)
    ca, cb = (sum(by[t].cost_usd for t in both) for by in (by_a, by_b))
    if _cost_up(ca, cb):  # cost only over tasks both variants pass
        regressions.append(f"overall: cost +{(cb / ca - 1):.0%} on tasks both pass")
    return Comparison(a_label, b_label, diffs, _summary(a), _summary(b), regressions)
