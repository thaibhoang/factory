"""Domain model shared by core and blocks (ARCHITECTURE §3)."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ROLES: tuple[str, ...] = ("ba", "pm", "tech", "dev", "gate_spec", "gate_plan", "gate_code", "qa")
GATE_ROLES: tuple[str, ...] = ("gate_spec", "gate_plan", "gate_code", "qa")
AUTHOR_ROLES: tuple[str, ...] = ("dev", "qa", "ba", "pm", "tech")
HUMAN = "human"
SYSTEM = "system"

FEATURE_RE = re.compile(r"^FEAT-(\d{3,})$")
TASK_RE = re.compile(r"^T-(\d{3,})-(\d{2,})$")

Severity = Literal["blocker", "major", "minor", "nit"]
FindingState = Literal["open", "claimed", "closed"]
FindingSource = Literal["gate", "qa", "verify", "anticheat"]
RunStatus = Literal["ok", "error", "timeout", "killed", "budget"]
JobState = Literal["queued", "leased", "done", "failed", "dead", "cancelled"]


def feature_of(subject: str) -> str | None:
    """FEAT-012 for FEAT-012 or T-012-03; None for anything else."""
    if FEATURE_RE.match(subject):
        return subject
    m = TASK_RE.match(subject)
    return f"FEAT-{m.group(1)}" if m else None


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ProjectRef(_Frozen):
    name: str
    repo_path: Path
    base_branch: str = "main"
    stack: str = ""


class RunPlan(_Frozen):
    run_id: str
    project: ProjectRef
    role: str
    subject: str
    worktree: Path
    model: str
    effort: str | None = None
    max_turns: int
    timeout_s: float
    max_cost_usd: float | None = None
    allowed_tools: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    attempt: int = 1
    labels: dict[str, str] = Field(default_factory=dict)


class AgentRequest(_Frozen):
    prompt: str
    system_append: str = ""
    cwd: Path
    model: str
    effort: str | None = None
    max_turns: int
    timeout_s: float
    max_cost_usd: float | None = None
    allowed_tools: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    transcript_path: Path
    # Not passed to claude; lets fakes and logs know what is running.
    role: str = ""
    subject: str = ""


class Usage(_Frozen):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    num_turns: int = 0


class OutageInfo(_Frozen):
    """Something outside the work is broken: no agent and no check can succeed until it is back."""

    kind: Literal["usage_limit", "auth", "api", "claude", "docker"]
    reason: str  # for the human
    until: datetime | None = None  # when it is back, if known
    # The try costs one of the job's attempts. For faults a job may cause itself or that only show after paid
    # work: retried a few times, then a human decides.
    counts: bool = False


class AgentResult(_Frozen):
    status: RunStatus
    exit_code: int | None = None
    final_text: str = ""
    usage: Usage = Field(default_factory=Usage)
    session_id: str | None = None
    transcript_path: Path | None = None
    kill_reason: str | None = None
    # Real model id from the stream (`system/init`), not the alias that was requested.
    model: str | None = None
    # True when no `result` event arrived and usage was summed from assistant messages (cost has no
    # total_cost_usd then: price it from tokens).
    usage_estimated: bool = False
    outage: OutageInfo | None = None  # the run failed for a reason outside the work
    subtype: str | None = None  # `result.subtype` (success, error_max_turns, error_max_budget_usd, …)


class Finding(BaseModel):
    """A review/verify finding. Gates write short ids (`F4`); stores qualify them (`T-012-03.F4`)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str = ""
    subject: str = ""
    sev: Severity
    ref: str = ""
    at: str | None = None
    msg: str
    state: FindingState = "open"
    rounds: int = 0
    source: FindingSource = "gate"
    opened_by: str | None = (
        None  # role that opened it (gate_spec, qa, system, …); approvals close only their own
    )


class TaskCard(BaseModel):
    """A task declared natively in a pm/tech handoff (`tasks:`), for contexts without task files (null)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str
    title: str = ""
    acs: list[str] = Field(default_factory=list)  # AC ids
    code: list[str] = Field(default_factory=list)  # files/globs it touches (fan-out batches)
    after: list[str] = Field(default_factory=list)  # task ids it waits for (merged first)
    labels: list[str] = Field(default_factory=list)  # e.g. [trivial]

    def meta(self) -> dict[str, Any]:
        """The `task_meta` card (ctxkit's shape)."""
        return self.model_dump(exclude={"id"})


class Handoff(BaseModel):
    """ctxkit handoff schema. YAML keys `from`/`to` map to `from_role`/`to_role`."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    subject: str
    from_role: str = Field(alias="from")
    to_role: str = Field(alias="to")
    status: str
    did: list[str] = Field(default_factory=list)
    refs: list[str] = Field(default_factory=list)
    changed: dict[str, list[str]] = Field(default_factory=dict)
    verify: dict[str, Any] | None = None
    findings: list[Finding] = Field(default_factory=list)
    closed: list[str] = Field(default_factory=list)
    resolves: list[str] = Field(default_factory=list)
    open: list[str] = Field(default_factory=list)
    next: str | None = None
    tasks: list[TaskCard] = Field(default_factory=list)  # pm/tech: task cards (NullContext stores them)
    id: str | None = None
    created: datetime | None = None

    def to_note(self) -> dict[str, Any]:
        """Plain dict in ctxkit form (`from`/`to`, empty fields dropped)."""
        d = self.model_dump(mode="json", by_alias=True, exclude_none=True)
        for f in d.get("findings", []):
            for k in ("subject", "state", "rounds", "source", "opened_by"):
                f.pop(k, None)
        return {k: v for k, v in d.items() if v not in ([], {})}


class ExecResult(_Frozen):
    cmd: list[str]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    timed_out: bool = False


class ExecSpec(_Frozen):
    argv: tuple[str, ...] | None = None
    shell: str | None = None
    cwd: Path
    env: dict[str, str] = Field(default_factory=dict)
    timeout_s: float | None = None
    network: Literal["none", "default"] = "none"
    image: str | None = None
    mounts: tuple[str, ...] = ()


class GateOutcome(_Frozen):
    passed: bool
    findings: list[Finding] = Field(default_factory=list)
    summary: str = ""
    details_path: Path | None = None


class Event(_Frozen):
    id: str
    ts: datetime
    kind: str
    project: str
    subject: str | None = None
    role: str | None = None
    run_id: str | None = None
    job_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class HumanRequest(_Frozen):
    """Something only a human can move on: an escalation, a dead job, a spec to approve or a finished
    feature (`cause`: ESCALATION_CAUSES | dead | approve_spec | feature_ready)."""

    id: str
    project: str
    subject: str
    role: str | None = None  # the stage that stopped
    cause: str
    reason: str = ""
    data: dict[str, Any] = Field(default_factory=dict)  # the event's data: questions, status, to, worktree, …
    run_id: str | None = None
    job_id: str | None = None
    state: Literal["open", "answered", "approved", "dismissed"] = "open"
    created_at: datetime
    answer: str | None = None
    closed_by: str | None = None
    closed_at: datetime | None = None
    next_job_id: str | None = None

    @property
    def questions(self) -> list[str]:
        q = self.data.get("questions")
        return [str(x) for x in q] if isinstance(q, list) else []


class DaySpend(_Frozen):
    """Money spent on one budget day, over all projects."""

    day: str  # YYYY-MM-DD in the budget's time zone
    spent_usd: float
    limit_usd: float | None = None  # grants for the day included; None: no daily limit


class Job(_Frozen):
    id: str
    kind: str = "stage"
    project: str
    subject: str
    role: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    state: JobState = "queued"
    attempts: int = 0
    max_attempts: int = 3
    not_before: datetime | None = None
    priority: int = 0
    idempotency_key: str | None = None
    lease_owner: str | None = None
    lease_until: datetime | None = None
    last_error: str | None = None


class Pack(_Frozen):
    """Context pack. `push`: the text must go into the prompt (False when a SessionStart hook pushes it).
    `env`: extra environment for the agent process (e.g. CTX_ROLE). `notes`: always put in the prompt, even
    when `push` is False (factory-side feedback the provider's own pack lacks, e.g. verify findings).
    `allowed_tools`: tools the provider's agent integration needs (e.g. `mcp__ctxkit`)."""

    text: str = ""
    tokens: int = 0
    hash: str = ""
    overflow: bool = False
    push: bool = True
    env: dict[str, str] = Field(default_factory=dict)
    notes: str = ""
    allowed_tools: tuple[str, ...] = ()


class StageResult(_Frozen):
    run_id: str | None
    handoff_id: str | None
    next_role: str | None
    status: Literal["routed", "escalated", "denied", "verify_failed", "waiting", "done"]
    enqueued: list[str] = Field(default_factory=list)
