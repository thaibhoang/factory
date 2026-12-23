"""Budgets: deny a run when a level is spent, else cap its `max_cost_usd` to the tightest remaining budget."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from factory.cost.config import BudgetConfig
from factory.models import FEATURE_RE
from factory.store.cost import Spent


@dataclass(frozen=True)
class Level:
    name: str  # task | feature | project_day | global_day
    limit: float
    spent: float

    @property
    def remaining(self) -> float:
        return self.limit - self.spent


@dataclass(frozen=True)
class BudgetDecision:
    denied: Level | None = None
    cap: float | None = None  # new max_cost_usd (None: no limit at all)
    warnings: list[Level] = field(default_factory=list)


def day_of(t: datetime, zone: ZoneInfo) -> str:
    return t.astimezone(zone).date().isoformat()


def levels(cfg: BudgetConfig, subject: str, feature: str | None, spent: Spent) -> list[Level]:
    out: list[Level] = []
    if cfg.per_task_usd is not None and not FEATURE_RE.match(subject):  # a feature is the feature level
        out.append(Level("task", cfg.per_task_usd, spent.task))
    if cfg.per_feature_usd is not None and feature is not None:
        out.append(Level("feature", cfg.per_feature_usd, spent.feature))
    if cfg.per_project_day_usd is not None:
        out.append(Level("project_day", cfg.per_project_day_usd, spent.project_day))
    if cfg.global_day_usd is not None:
        out.append(Level("global_day", cfg.global_day_usd, spent.global_day))
    return out


def decide(cfg: BudgetConfig, lv: list[Level], plan_cap: float | None) -> BudgetDecision:
    for level in lv:
        if level.remaining <= 0:
            return BudgetDecision(denied=level)
    caps = [x for x in (plan_cap, cfg.per_run_usd, *(level.remaining for level in lv)) if x is not None]
    warnings = [level for level in lv if level.spent >= cfg.warn_ratio * level.limit]
    return BudgetDecision(cap=min(caps) if caps else None, warnings=warnings)
