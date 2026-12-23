"""Golden-task evals block (`factory.evals`): harness, variant comparison, `factory evals …` CLI."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from factory.plugins import Plugin


class EvalsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    golden_dir: Path | None = None  # default: golden/ next to the factory sources
    max_steps: int = Field(default=60, ge=1)  # stage jobs per task before the run counts as max_steps
    hidden_timeout_s: float = Field(default=600, gt=0)  # per must_pass command


def _plugin() -> Plugin:
    from factory.evals.cli import cli

    return Plugin(name="evals", config_model=EvalsConfig, cli=cli)


PLUGIN = _plugin()
