"""Ports (ARCHITECTURE §4): all I/O goes through these Protocols. Fakes live in tests/fakes.py."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from factory.models import (
    AgentRequest,
    AgentResult,
    Event,
    ExecResult,
    ExecSpec,
    Finding,
    Handoff,
    Job,
    OutageInfo,
    Pack,
    ProjectRef,
)


@dataclass(frozen=True)
class Continue:
    pass


@dataclass(frozen=True)
class Kill:
    reason: str


StreamAction = Continue | Kill
CONTINUE = Continue()
StreamCallback = Callable[[dict[str, Any]], StreamAction]


class Clock(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, s: float) -> None: ...


class Proc(Protocol):
    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        stdin: str | None = None,
    ) -> ExecResult: ...


class Git(Protocol):
    def worktree_add(self, repo: Path, path: Path, branch: str, base: str) -> None: ...
    def worktree_attach(self, repo: Path, path: Path, branch: str) -> None: ...  # existing branch
    def worktree_remove(self, repo: Path, path: Path) -> None: ...
    def diff(self, cwd: Path, base: str) -> str: ...  # base vs working tree, untracked included
    def changed_files(self, cwd: Path, base: str) -> list[str]: ...
    def rev_parse(self, cwd: Path, ref: str) -> str: ...
    def commit_all(self, cwd: Path, message: str) -> str | None: ...  # None when nothing to commit
    def merge_no_ff(self, cwd: Path, branch: str, message: str) -> str: ...
    def merge_abort(self, cwd: Path) -> None: ...  # after a conflicting merge_no_ff (GitError)
    def current_branch(self, cwd: Path) -> str: ...


class AgentRunner(Protocol):
    def run(self, req: AgentRequest, on_stream: StreamCallback | None = None) -> AgentResult: ...


class ContextProvider(Protocol):
    """Packs context and owns handoffs/findings/routing. `project` scopes the store (subjects repeat
    across projects); `worktree` is where the agent works."""

    def pack(
        self, project: ProjectRef, worktree: Path, role: str, subject: str, payload: Mapping[str, Any]
    ) -> Pack: ...
    def statuses(self, role: str, subject: str) -> list[str]: ...  # what a `role` run on `subject` may say
    def latest_handoff(self, project: ProjectRef, worktree: Path, subject: str) -> Handoff | None: ...
    def validate(self, project: ProjectRef, worktree: Path, h: Handoff) -> list[str]: ...
    def submit_handoff(self, project: ProjectRef, worktree: Path, h: Handoff) -> Handoff: ...  # assigns id
    def route(self, project: ProjectRef, worktree: Path, h: Handoff) -> str: ...  # next role or "human"
    def builds_whole_features(self) -> bool: ...  # dev may get a feature that has no tasks
    def finishes(self, project: ProjectRef, worktree: Path, h: Handoff) -> bool: ...
    # `h` ends its feature: the orchestrator stops and asks a human to review instead of routing
    def findings(self, project: ProjectRef, worktree: Path, subject: str) -> list[Finding]: ...
    def checks_passed(self, project: ProjectRef, worktree: Path, subject: str, role: str) -> None: ...
    # `role`'s run got ≥1 after_agent outcome and all passed: close the verify/anticheat findings sent to it
    def reset_rounds(self, project: ProjectRef, worktree: Path, subject: str) -> None: ...
    # a human answered an escalation: open findings of `subject` stay open but count rounds from 0 again
    def tasks(self, project: ProjectRef, worktree: Path, feature: str) -> dict[str, str]: ...
    # task id -> effective status (todo, doing, review, qa, done, blocked)
    def task_meta(self, project: ProjectRef, worktree: Path, task: str) -> dict[str, Any]: ...

    # task card metadata ({} when unknown); core reads `acs` (list of AC ids) and `labels` (dict)


class Sandbox(Protocol):
    def exec(self, spec: ExecSpec) -> ExecResult: ...


class JobQueue(Protocol):
    def enqueue(self, job: Job) -> Job: ...  # idempotent on idempotency_key: returns the existing job
    def lease(self, owner: str, kinds: list[str], lease_s: float) -> Job | None: ...
    def complete(self, job_id: str) -> None: ...
    def fail(self, job_id: str, error: str, *, retry: bool) -> None: ...
    def postpone(self, job_id: str, info: OutageInfo) -> datetime: ...

    # an outage: the job waits in the queue again and NO job is leased before the returned time


class Worker(Protocol):
    """Lease/run loop. Owns job placement: it may set `job.payload["worktree"]` (e.g. per-task worktrees)
    before calling `orch.run_stage(job)`, and merges/cleans up afterwards. `orch` is an Orchestrator."""

    def work(self, orch: Any, *, once: bool = False, max_jobs: int | None = None) -> int: ...  # jobs leased


class EventSink(Protocol):
    def emit(self, e: Event) -> None: ...


class Outage(Exception):
    """Stops a stage without a verdict on its work: the worker postpones the job (`JobQueue.postpone`). Hooks
    let it through."""

    def __init__(self, info: OutageInfo) -> None:
        super().__init__(info.reason)
        self.info = info


class HandoffError(ValueError):
    """submit_handoff rejected a handoff."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors
