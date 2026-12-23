"""EvalResult: what one golden task run measured."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# done: qa accepted the start subject as done; human: escalated; budget: task budget spent;
# stalled: queue empty without done; max_steps: step cap hit; error: the harness itself failed
Outcome = Literal["done", "human", "budget", "stalled", "max_steps", "error"]


class EvalResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: str
    passed: bool  # outcome done + every must_pass command green + no must_not_change file touched
    outcome: Outcome
    cost_usd: float = 0.0
    tokens: int = 0  # input + output + cache read/write, summed over every agent run
    rounds: int = 0  # agent runs (stages incl. handoff fix-ups)
    wall_s: float = 0.0
    escalations: int = 0
    loop_kills: int = 0  # runs killed by an on_stream hook + loop-cap (max_visits) escalations
    verify_fails: int = 0  # after_agent.failed events
    failures: list[str] = Field(default_factory=list)  # short reasons, for humans
