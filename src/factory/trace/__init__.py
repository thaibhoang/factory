"""Trace plugin: per-run transcript summaries (`on_event`), metrics and the `factory trace …` CLI."""

from __future__ import annotations

import logging
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from factory import events as ev
from factory.config import FactoryConfig
from factory.hooks import HookRegistry
from factory.models import Event
from factory.plugins import Plugin
from factory.services import Services
from factory.store.trace import TraceRepo
from factory.trace.cli import cli
from factory.trace.transcript import summarize

log = logging.getLogger(__name__)


class TraceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transcripts: bool = True  # summarize each run's transcript after it finishes


class Recorder:
    def __init__(self, services: Services) -> None:
        self.s = services
        self.repo = TraceRepo(services.store.db)

    def on_event(self, e: Event) -> None:
        if e.kind != ev.RUN_FINISHED or not e.run_id:
            return
        run = self.s.store.runs.get(e.run_id)
        path = Path(run["transcript_path"]) if run and run["transcript_path"] else None
        if path is None or not path.is_file():
            return
        s = summarize(path)
        self.repo.record(
            e.run_id,
            turns=s.turns,
            tools=dict(s.tools),
            tool_input_bytes=s.tool_input_bytes,
            tool_result_bytes=s.tool_result_bytes,
        )


def register(reg: HookRegistry, services: Services, cfg: FactoryConfig) -> None:
    tcfg = cfg.section("trace")
    assert isinstance(tcfg, TraceConfig)
    if tcfg.transcripts:
        reg.add_on_event(Recorder(services).on_event)


PLUGIN = Plugin(name="trace", register=register, config_model=TraceConfig, cli=cli)

__all__ = ["PLUGIN", "Recorder"]
