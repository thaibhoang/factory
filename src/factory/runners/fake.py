"""FakeRunner: scripted AgentRunner for tests and golden runs (no process, no network)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from factory.models import AgentRequest, AgentResult, RunStatus, Usage
from factory.ports import Kill, StreamCallback


@dataclass
class FakeTurn:
    text: str = ""
    status: RunStatus = "ok"
    events: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    effect: Callable[[AgentRequest], None] | None = None  # e.g. edit files in req.cwd


TurnLike = FakeTurn | str
Handler = Callable[[AgentRequest], TurnLike]


class FakeRunner:
    """Turns are looked up by (role, subject), then by role, consumed in order. Or pass a handler."""

    def __init__(self, handler: Handler | None = None) -> None:
        self.handler = handler
        self.script: dict[tuple[str, str | None], list[TurnLike]] = {}
        self.calls: list[AgentRequest] = []

    def add(self, role: str, *turns: TurnLike, subject: str | None = None) -> FakeRunner:
        self.script.setdefault((role, subject), []).extend(turns)
        return self

    @classmethod
    def from_file(cls, path: Path) -> FakeRunner:
        """YAML list of `{role, subject?, text, status?, cost_usd?}`."""
        r = cls()
        for item in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            usage = Usage(cost_usd=float(item.get("cost_usd", 0.0)))
            r.add(
                item["role"],
                FakeTurn(text=item.get("text", ""), status=item.get("status", "ok"), usage=usage),
                subject=item.get("subject"),
            )
        return r

    def pending(self) -> int:
        return sum(len(v) for v in self.script.values())

    def _next(self, req: AgentRequest) -> FakeTurn:
        if self.handler is not None:
            turn = self.handler(req)
        else:
            for key in ((req.role, req.subject), (req.role, None)):
                if self.script.get(key):
                    turn = self.script[key].pop(0)
                    break
            else:
                raise LookupError(f"FakeRunner: no scripted turn for role={req.role} subject={req.subject}")
        return FakeTurn(text=turn) if isinstance(turn, str) else turn

    def run(self, req: AgentRequest, on_stream: StreamCallback | None = None) -> AgentResult:
        self.calls.append(req)
        turn = self._next(req)
        if turn.effect is not None:
            turn.effect(req)
        req.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        result_ev = {
            "type": "result",
            "subtype": "success",
            "result": turn.text,
            "total_cost_usd": turn.usage.cost_usd,
            "num_turns": turn.usage.num_turns,
        }
        with open(req.transcript_path, "a", encoding="utf-8") as tf:
            for ev in [*turn.events, result_ev]:
                tf.write(json.dumps(ev) + "\n")
                if on_stream is not None:
                    action = on_stream(ev)
                    if isinstance(action, Kill):
                        return AgentResult(
                            status="killed",
                            exit_code=-15,
                            usage=turn.usage,
                            transcript_path=req.transcript_path,
                            kill_reason=action.reason,
                        )
        return AgentResult(
            status=turn.status,
            exit_code=0 if turn.status == "ok" else 1,
            final_text=turn.text,
            usage=turn.usage,
            session_id="fake-session",
            subtype="success" if turn.status == "ok" else None,
            transcript_path=req.transcript_path,
        )
