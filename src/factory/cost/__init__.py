"""Cost governor: budgets + model routing (`plan_run`), loop detector (`on_stream`), spend (`on_event`)."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from factory import events as ev
from factory.config import FactoryConfig
from factory.cost.budget import Level, day_of, decide, levels
from factory.cost.config import CostConfig
from factory.cost.loopdetect import LoopDetector
from factory.cost.pricing import cost_of, drifted, effective_cost
from factory.cost.routing_policy import RouteInput, route
from factory.hooks import HookRegistry, RunDenied, StageCtx
from factory.ids import new_id
from factory.models import DaySpend, Event, RunPlan, Usage, feature_of
from factory.plugins import Plugin
from factory.ports import CONTINUE, Kill, StreamAction
from factory.services import Services
from factory.store.cost import CostRepo, RunCost, Spent

log = logging.getLogger(__name__)

BUDGET_WARNING = "budget.warning"  # data: level, key, day, spent, limit (once per level, key and day)
BUDGET_EXCEEDED = ev.BUDGET_EXCEEDED  # data: level, key, spent, limit (the run is denied)
COST_ROUTED = "cost.routed"  # data: model, effort, from_model, from_effort, rules
COST_DRIFT = "cost.drift"  # data: reported, computed, model
COST_UNPRICED = "cost.unpriced"  # data: model, priced_as (the dearest known price: budgets fail closed)
LOOP_DETECTED = ev.LOOP_DETECTED  # data: rule, evidence


class CostGovernor:
    def __init__(self, services: Services, cfg: FactoryConfig, ccfg: CostConfig) -> None:
        self.s = services
        self.cfg = cfg
        self.c = ccfg
        self.repo = CostRepo(services.store.db)
        self.detectors: dict[str, LoopDetector] = {}

    def _emit(self, kind: str, plan: RunPlan, **data: Any) -> None:
        now = self.s.clock.now()
        self.s.events.emit(
            Event(
                id=new_id("E", now),
                ts=now,
                kind=kind,
                project=plan.project.name,
                subject=plan.subject,
                role=plan.role,
                run_id=plan.run_id,
                job_id=plan.labels.get("job_id"),
                data=data,
            )
        )

    def _emit_like(self, e: Event, kind: str, data: dict[str, Any]) -> None:
        """An event about the same run as `e`."""
        self.s.events.emit(e.model_copy(update={"id": new_id("E", e.ts), "kind": kind, "data": data}))

    def _levels(self, project: str, subject: str, feature: str | None, spent: Spent, day: str) -> list[Level]:
        """The configured levels with the human's top-ups."""
        return [
            replace(lv, limit=lv.limit + self.s.store.human.granted(lv.name, lv.key, day))
            for lv in levels(self.c.budget, project, subject, feature, spent)
        ]

    def today(self) -> DaySpend:
        """Spending and limit of the `global_day` level, as `plan_run` sees them."""
        day = day_of(self.s.clock.now(), self.c.zone)
        spent = self.repo.spent("", "", None, day)  # no project: only the global sum applies
        lvs = self._levels("", "", None, spent, day)
        limit = next((lv.limit for lv in lvs if lv.name == "global_day"), None)
        return DaySpend(day=day, spent_usd=spent.global_day, limit_usd=limit)

    # -- plan_run: budgets, then model routing, then the turn cap
    def plan_run(self, plan: RunPlan, ctx: StageCtx) -> RunPlan:
        b = self.c.budget
        feature = feature_of(plan.subject)
        day = day_of(self.s.clock.now(), self.c.zone)
        spent = self.repo.spent(plan.project.name, plan.subject, feature, day)
        lvs = self._levels(plan.project.name, plan.subject, feature, spent, day)
        d = decide(b, lvs, plan.max_cost_usd)
        if d.denied is not None:
            lv = d.denied
            data = {"level": lv.name, "key": lv.key, "spent": round(lv.spent, 6), "limit": lv.limit}
            if lv.name.endswith("_day"):
                data["day"] = day  # a grant on a daily level is for that day only
            self._emit(BUDGET_EXCEEDED, plan, **data)
            raise RunDenied(f"{lv.name} budget spent: ${lv.spent:.2f} of ${lv.limit:.2f}", escalate=True)
        for w in d.warnings:
            if not self.repo.warned(w.name, w.key, day):  # once per level, key and day
                self._emit(
                    BUDGET_WARNING,
                    plan,
                    level=w.name,
                    key=w.key,
                    day=day,
                    spent=round(w.spent, 6),
                    limit=w.limit,
                )

        payload = ctx.job.payload
        findings = self.s.context.findings(ctx.project, plan.worktree, plan.subject)  # a hook may move it
        x = RouteInput(
            role=plan.role,
            attempt=plan.attempt,
            finding_rounds=[f.rounds for f in findings if f.state != "closed"],
            verify_fails=self.repo.verify_fail_streak(plan.project.name, plan.subject),
            prev_status=self.repo.last_run_status(plan.project.name, plan.subject, plan.role),
            labels=plan.labels,
        )
        choice = route(self.c.routing, x, plan.model, plan.effort)
        model = plan.model if "model" in payload else choice.model  # an explicit job override wins
        effort = plan.effort if "effort" in payload else choice.effort
        if (model, effort) != (plan.model, plan.effort):
            self._emit(
                COST_ROUTED,
                plan,
                model=model,
                effort=effort,
                from_model=plan.model,
                from_effort=plan.effort,
                rules=list(choice.rules),
            )
        turns = min(plan.max_turns, self.c.max_turns.get(plan.role, self.cfg.role(plan.role).max_turns))
        return plan.model_copy(
            update={"model": model, "effort": effort, "max_cost_usd": d.cap, "max_turns": turns}
        )

    # -- on_stream: loop detector, one per run
    def on_stream(self, plan: RunPlan, event: dict[str, Any]) -> StreamAction:
        det = self.detectors.get(plan.run_id)
        if det is None:
            cap = self.c.loop.turn_cap.get(plan.role, plan.max_turns)
            det = self.detectors[plan.run_id] = LoopDetector(self.c.loop, cap)
        loop = det.feed(event)
        if loop is None:
            return CONTINUE
        self._emit(LOOP_DETECTED, plan, rule=loop.rule, evidence=loop.evidence)
        return Kill(f"loop {loop.rule}: {loop.evidence}")

    # -- on_event: record the spend of every finished run
    def on_event(self, e: Event) -> None:
        if e.kind != ev.RUN_FINISHED or not e.run_id:
            return
        self.detectors.pop(e.run_id, None)
        run = self.s.store.runs.get(e.run_id)
        if run is None:
            log.warning("run.finished for unknown run %s", e.run_id)
            return
        d = e.data
        model = str(d.get("model_used") or run["model"])
        usage = Usage(
            input_tokens=int(d.get("input_tokens") or 0),
            output_tokens=int(d.get("output_tokens") or 0),
            cache_read_tokens=int(d.get("cache_read_tokens") or 0),
            cache_write_tokens=int(d.get("cache_write_tokens") or 0),
        )
        reported = float(d.get("cost_usd") or 0.0)
        computed = cost_of(usage, model, self.c.pricing)
        if computed is None:  # unknown model: price it as the dearest known one, never as free
            dearest = max(self.c.pricing, key=lambda k: self.c.pricing[k].output)
            log.warning("no price for model %s (run %s): priced as %s", model, e.run_id, dearest)
            self._emit_like(e, COST_UNPRICED, {"model": model, "priced_as": dearest})
            computed = cost_of(usage, dearest, self.c.pricing)
        elif drifted(reported, computed, self.c.drift_ratio):
            data = {"reported": reported, "computed": round(computed or 0.0, 6), "model": model}
            self._emit_like(e, COST_DRIFT, data)
        self.repo.record(
            RunCost(
                run_id=e.run_id,
                project=e.project,
                subject=run["subject"],
                feature=feature_of(run["subject"]),
                role=run["role"],
                model=model,
                day=day_of(e.ts, self.c.zone),
                ts=e.ts.isoformat(),
                reported_usd=reported,
                computed_usd=computed,
                cost_usd=effective_cost(reported, computed, bool(d.get("usage_estimated"))),
            )
        )


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    ccfg = cfg.section("cost")
    assert isinstance(ccfg, CostConfig)
    gov = CostGovernor(services, cfg, ccfg)
    reg.add_plan_run(gov.plan_run)
    reg.set_day_spend(gov.today)
    if ccfg.loop.enabled:
        reg.add_on_stream(gov.on_stream)
    reg.add_on_event(gov.on_event)


PLUGIN = Plugin(name="cost", register=register, config_model=CostConfig)

__all__ = ["PLUGIN", "CostGovernor"]
