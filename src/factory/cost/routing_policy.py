"""Model routing policy: a pure function of the run's situation and the configured rules (data, not code)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from factory.cost.config import RouteRule, RouteWhen


@dataclass(frozen=True)
class RouteInput:
    role: str
    attempt: int = 1
    finding_rounds: Sequence[int] = ()  # rounds of the open findings on the subject
    verify_fails: int = 0  # consecutive verify_failed handoffs on the subject
    prev_status: str | None = None  # previous run of this role on the subject
    labels: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class RouteChoice:
    model: str
    effort: str | None
    rules: tuple[int, ...] = ()  # indices of the rules that matched


def _truthy(v: object) -> bool:
    return v not in (None, False, 0, "", "0", "false", "False", "no")


def matches(w: RouteWhen, x: RouteInput) -> bool:
    return (
        (w.role is None or x.role in w.role)
        and (w.attempt_gte is None or x.attempt >= w.attempt_gte)
        and (w.finding_rounds_gte is None or any(r >= w.finding_rounds_gte for r in x.finding_rounds))
        and (w.verify_fails_gte is None or x.verify_fails >= w.verify_fails_gte)
        and (w.prev_status is None or x.prev_status in w.prev_status)
        and (w.labels is None or all(_truthy(x.labels.get(k)) for k in w.labels))
    )


def route(rules: Sequence[RouteRule], x: RouteInput, model: str, effort: str | None) -> RouteChoice:
    """Start from the role defaults; every matching rule applies its `set` in order (later rules win)."""
    hit: list[int] = []
    for i, r in enumerate(rules):
        if matches(r.when, x):
            hit.append(i)
            model = r.set.model or model
            effort = r.set.effort or effort
    return RouteChoice(model, effort, tuple(hit))
