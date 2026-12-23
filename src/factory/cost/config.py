"""`cost:` config section. Defaults (pricing, routing rules) live in `cost/defaults.yaml`."""

from __future__ import annotations

from functools import cache
from importlib import resources
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Price(_Strict):
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float = 0.0
    cache_write: float = 0.0


class BudgetConfig(_Strict):
    """USD limits; `null` disables a level. Shipped values (on by default) are in `cost/defaults.yaml`."""

    per_run_usd: float | None = None  # caps each run's --max-budget-usd
    per_task_usd: float | None = None
    per_feature_usd: float | None = None  # feature + its tasks
    per_project_day_usd: float | None = None
    global_day_usd: float | None = None
    warn_ratio: float = 0.8  # `budget.warning` once spend reaches this share of a limit (once per day)
    min_run_usd: float = 0.05  # deny instead of starting a run with less than this left


class LoopConfig(_Strict):
    enabled: bool = True
    same_call: int = 4  # identical tool call (name + input) with no new edit in between
    same_failure: int = 3  # identical recognised failure (tests + message) with no edit in between
    no_edit_turns: int = 15  # turns without Edit/Write after the first edit
    turn_cap: dict[str, int] = Field(default_factory=dict)  # per role; default: the plan's max_turns


class RouteWhen(_Strict):
    role: list[str] | None = None
    attempt_gte: int | None = None
    finding_rounds_gte: int | None = None  # any open finding on the subject with rounds ≥ N
    verify_fails_gte: int | None = None  # consecutive verify_failed handoffs on the subject
    prev_status: list[str] | None = None  # status of the previous run of this role on the subject
    labels: list[str] | None = None  # every label is truthy in RunPlan.labels

    @field_validator("role", "prev_status", "labels", mode="before")
    @classmethod
    def _one_or_many(cls, v: object) -> object:
        return [v] if isinstance(v, str) else v


class RouteSet(_Strict):
    model: str | None = None
    effort: str | None = None


class RouteRule(_Strict):
    when: RouteWhen = Field(default_factory=RouteWhen)
    set: RouteSet


@cache
def _defaults() -> dict[str, Any]:
    text = resources.files("factory.cost").joinpath("defaults.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return data


class CostConfig(_Strict):
    tz: str = "UTC"  # day boundaries of the daily budgets and of `day` in reports
    pricing: dict[str, Price] = Field(default_factory=dict)  # merged over the defaults per model
    drift_ratio: float = 0.05  # |reported - computed| / reported above this → `cost.drift`
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    max_turns: dict[str, int] = Field(default_factory=dict)  # per role cap; default: roles.<role>.max_turns
    routing: list[RouteRule] = Field(default_factory=list)  # replaces the default rules when given
    loop: LoopConfig = Field(default_factory=LoopConfig)

    @model_validator(mode="before")
    @classmethod
    def _with_defaults(cls, data: Any) -> Any:
        data = dict(data or {})
        d = _defaults()
        data["pricing"] = {**d["pricing"], **(data.get("pricing") or {})}
        data["budget"] = {**d["budget"], **(data.get("budget") or {})}  # a level set to null stays off
        if data.get("routing") is None:
            data["routing"] = d["routing"]
        return data

    @field_validator("tz")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"unknown time zone {v!r}") from e
        return v

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)
