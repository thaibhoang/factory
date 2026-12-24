"""Hook points and provider registry (ARCHITECTURE §5).

Deciders (`plan_run`, `on_stream`, `after_agent`) fail closed when they raise; observers (`on_event`) are
logged and swallowed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from factory.models import (
    AgentResult,
    DaySpend,
    Event,
    Finding,
    GateOutcome,
    Handoff,
    Job,
    ProjectRef,
    RunPlan,
)
from factory.ports import CONTINUE, Kill, Outage, StreamAction

if TYPE_CHECKING:
    from factory.config import FactoryConfig
    from factory.services import Deps, Services

log = logging.getLogger(__name__)


class RunDenied(Exception):
    """Raised by a `plan_run` hook to stop a stage before the agent runs."""

    def __init__(self, reason: str, escalate: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.escalate = escalate


@dataclass(frozen=True)
class StageCtx:
    job: Job
    project: ProjectRef
    plan: RunPlan
    worktree: Path
    services: Services
    cfg: FactoryConfig


PlanRunHook = Callable[[RunPlan, StageCtx], RunPlan]
OnStreamHook = Callable[[RunPlan, dict[str, Any]], StreamAction]
AfterAgentHook = Callable[[StageCtx, AgentResult, Handoff | None], GateOutcome | None]
OnEventHook = Callable[[Event], None]
DaySpendFn = Callable[[], DaySpend]
ProviderFn = Callable[["FactoryConfig", "Deps"], Any]

PROVIDER_KINDS = ("sandbox", "queue", "context", "runner", "worker")


def _name(fn: object) -> str:
    return getattr(fn, "__qualname__", repr(fn))


class HookRegistry:
    def __init__(self) -> None:
        self._plan_run: list[PlanRunHook] = []
        self._on_stream: list[OnStreamHook] = []
        self._after_agent: list[AfterAgentHook] = []
        self._on_event: list[OnEventHook] = []
        self._day_spend: DaySpendFn | None = None
        self._providers: dict[str, dict[str, ProviderFn]] = {k: {} for k in PROVIDER_KINDS}

    # -- registration
    def add_plan_run(self, fn: PlanRunHook) -> None:
        self._plan_run.append(fn)

    def add_on_stream(self, fn: OnStreamHook) -> None:
        self._on_stream.append(fn)

    def add_after_agent(self, fn: AfterAgentHook) -> None:
        self._after_agent.append(fn)

    def add_on_event(self, fn: OnEventHook) -> None:
        self._on_event.append(fn)

    def provide(self, kind: str, name: str, factory_fn: ProviderFn) -> None:
        if kind not in self._providers:
            raise ValueError(f"unknown provider kind {kind!r} (known: {', '.join(PROVIDER_KINDS)})")
        self._providers[kind][name] = factory_fn

    def provider(self, kind: str, name: str) -> ProviderFn:
        try:
            return self._providers[kind][name]
        except KeyError:
            known = ", ".join(sorted(self._providers.get(kind, {}))) or "none"
            raise ValueError(f"no {kind} provider named {name!r} (known: {known})") from None

    @property
    def has_on_stream(self) -> bool:
        return bool(self._on_stream)

    def set_day_spend(self, fn: DaySpendFn) -> None:
        """Who knows today's spending and limit (the cost block). `fn` only reads the database."""
        self._day_spend = fn

    def day_spend(self) -> DaySpend | None:
        """None when nobody registered."""
        return self._day_spend() if self._day_spend else None

    # -- dispatch
    def run_plan_run(self, plan: RunPlan, ctx: StageCtx) -> RunPlan:
        """Chain; RunDenied and Outage propagate. Any other exception denies the run (fail closed)."""
        for fn in self._plan_run:
            try:
                plan = fn(plan, ctx)
            except (RunDenied, Outage):
                raise
            except Exception as e:
                log.exception("plan_run hook %s failed", _name(fn))
                raise RunDenied(f"plan_run hook {_name(fn)} failed: {e}") from e
        return plan

    def run_on_stream(self, plan: RunPlan, event: dict[str, Any]) -> StreamAction:
        """First Kill wins. A raising hook kills the run (fail closed)."""
        for fn in self._on_stream:
            try:
                action = fn(plan, event)
            except Exception as e:
                log.exception("on_stream hook %s failed", _name(fn))
                return Kill(f"on_stream hook {_name(fn)} failed: {e}")
            if isinstance(action, Kill):
                return action
        return CONTINUE

    def run_after_agent(
        self, ctx: StageCtx, result: AgentResult, handoff: Handoff | None
    ) -> list[GateOutcome]:
        """All hooks run. A raising hook yields a failed outcome (fail closed); Outage propagates."""
        out: list[GateOutcome] = []
        for fn in self._after_agent:
            try:
                o = fn(ctx, result, handoff)
            except Outage:  # the check could not run: no verdict
                raise
            except Exception as e:
                log.exception("after_agent hook %s failed", _name(fn))
                msg = f"after_agent hook {_name(fn)} failed: {type(e).__name__}: {e}"[:300]
                o = GateOutcome(
                    passed=False,
                    summary=msg,
                    findings=[
                        Finding(
                            id="V-hook-" + re.sub(r"[^A-Za-z0-9_-]+", "-", _name(fn)),
                            sev="blocker",
                            msg=msg,
                            source="verify",
                        )
                    ],
                )
            if o is not None:
                out.append(o)
        return out

    def dispatch_event(self, e: Event) -> None:
        for fn in self._on_event:
            try:
                fn(e)
            except Exception:
                log.exception("on_event hook %s failed for %s", _name(fn), e.kind)
