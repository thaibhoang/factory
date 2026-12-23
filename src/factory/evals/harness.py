"""Golden-task harness: run each task of a suite through the factory and score it with hidden tests.

Per task: seed repo → fresh git repo under `<work_dir>/<run_id>/<task>/repo` → `Services` built from the
variant config (own state dir, so the task's runs/events never mix with others) → start `stage` job →
drive `services.worker` one job at a time until done/human/budget → copy `hidden/` in → `must_pass` through
the Sandbox port → `EvalResult` recorded in the eval store, tagged with the run's variant.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from factory import events as ev
from factory.config import config_from_dict
from factory.evals.golden import GoldenTask
from factory.evals.result import EvalResult, Outcome
from factory.ids import new_id
from factory.models import AgentRequest, ExecSpec, Job, Usage
from factory.orchestrator import Orchestrator
from factory.ports import Clock, Proc
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services, build_services
from factory.store.learning import EvalRepo, EvalRun, ts_text

log = logging.getLogger(__name__)

PROJECT = "eval"
GIT_ID = ["-c", "user.name=factory-evals", "-c", "user.email=evals@factory.invalid"]
TAIL = 400

# Scripted happy path for --fake: role -> (status, to). The dev turn also writes the solution files.
FAKE_FLOW: dict[str, tuple[str, str]] = {
    "ba": ("spec_ready", "pm"),
    "gate_spec": ("approved", "pm"),
    "pm": ("ready_for_dev", "dev"),
    "tech": ("plan_ready", "pm"),
    "gate_plan": ("approved", "dev"),
    "dev": ("ready_for_review", "gate_code"),
    "gate_code": ("approved", "qa"),
    "qa": ("done", "pm"),
}
FAKE_USAGE = Usage(input_tokens=1000, output_tokens=200, cost_usd=0.01, num_turns=3)


def config_hash(base: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(base, sort_keys=True, default=str).encode()).hexdigest()[:12]


def fake_runner(task: GoldenTask, solution: str) -> FakeRunner:
    """A FakeRunner that walks the happy path; its dev writes `fake/<solution>/` over the worktree."""
    src = task.fake_dir(solution)
    if not src.is_dir():
        raise FileNotFoundError(f"{task.id}: no scripted solution {src}")

    def handler(req: AgentRequest) -> FakeTurn:
        status, to = FAKE_FLOW[req.role]
        note = {
            "subject": req.subject,
            "from": req.role,
            "to": to,
            "status": status,
            "did": [f"{req.role} (fake)"],
        }
        text = f"Done.\n\n```handoff\n{yaml.safe_dump(note, sort_keys=False)}```\n"

        def write_solution(r: AgentRequest) -> None:
            shutil.copytree(src, r.cwd, dirs_exist_ok=True)

        return FakeTurn(text=text, usage=FAKE_USAGE, effect=write_solution if req.role == "dev" else None)

    return FakeRunner(handler=handler)


@dataclass(frozen=True)
class Variant:
    label: str
    config_hash: str
    git_sha: str

    @property
    def name(self) -> str:
        return f"{self.label}@{self.config_hash[:8]}+{self.git_sha[:8]}"


class Harness:
    """`base` is the raw variant config (factory.yaml as a dict); `base_dir` resolves its relative paths."""

    def __init__(
        self,
        base: dict[str, Any],
        base_dir: Path,
        evals: EvalRepo,
        work_dir: Path,
        *,
        clock: Clock,
        proc: Proc,
        max_steps: int = 60,
        hidden_timeout_s: float = 600,
        build: Callable[..., Services] = build_services,
    ) -> None:
        self.base = base
        self.base_dir = base_dir
        self.evals = evals
        self.work_dir = work_dir
        self.clock = clock
        self.proc = proc
        self.max_steps = max_steps
        self.hidden_timeout_s = hidden_timeout_s
        self.build = build

    def variant(self, label: str) -> Variant:
        r = self.proc.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent, timeout_s=30)
        sha = r.stdout.strip() if r.exit_code == 0 and r.stdout.strip() else "unknown"
        return Variant(label=label, config_hash=config_hash(self.base), git_sha=sha)

    def run_suite(
        self, suite: str, tasks: list[GoldenTask], label: str, *, fake: str | None = None
    ) -> tuple[str, list[EvalResult]]:
        v = self.variant(label)
        run_id = new_id("EV", self.clock.now())
        self.evals.start_run(
            EvalRun(
                id=run_id,
                label=label,
                config_hash=v.config_hash,
                git_sha=v.git_sha,
                suite=suite,
                fake=fake,
                started_at=ts_text(self.clock.now()),
                finished_at=None,
            )
        )
        results = []
        for task in tasks:
            r = self.run_task(task, run_id, fake=fake)
            self.evals.add_result(run_id, r)
            results.append(r)
        self.evals.finish_run(run_id, self.clock.now())
        return run_id, results

    def run_task(self, task: GoldenTask, run_id: str, *, fake: str | None = None) -> EvalResult:
        t0 = self.clock.now()
        try:
            r = self._run_task(task, self.work_dir / run_id / task.id, fake)
        except Exception as e:  # one broken task must not lose the suite
            log.exception("eval task %s failed in the harness", task.id)
            r = EvalResult(
                task_id=task.id, passed=False, outcome="error", failures=[f"{type(e).__name__}: {e}"]
            )
        return r.model_copy(update={"wall_s": (self.clock.now() - t0).total_seconds()})

    # -- one task
    def _run_task(self, task: GoldenTask, work: Path, fake: str | None) -> EvalResult:
        repo = work / "repo"
        base_sha = self._materialize(task, repo)
        user = {
            **self.base,
            "state_dir": str(work / "state"),
            "projects": {PROJECT: {"repo_path": str(repo), "base_branch": "main", "stack": task.spec.stack}},
        }
        if task.spec.max_visits_without_progress is not None:
            user["max_visits_without_progress"] = task.spec.max_visits_without_progress
        if fake is not None:
            user["runner"] = {**(self.base.get("runner") or {}), "kind": "fake"}
            user["runner"].pop("script", None)
        cfg = config_from_dict(user, base_dir=self.base_dir)
        s = self.build(
            cfg, clock=self.clock, proc=self.proc, runner=fake_runner(task, fake) if fake else None
        )
        try:
            outcome = self._drive(Orchestrator(cfg, s), s, task)
            changed = s.git.changed_files(repo, base_sha)
            failures = [
                f"changed forbidden file {p}" for p in changed if _matches(p, task.expect.must_not_change)
            ]
            if outcome != "done":
                failures.insert(0, f"factory outcome {outcome}")
            shutil.copytree(task.hidden_dir, repo, dirs_exist_ok=True)
            for cmd in task.expect.must_pass:
                res = s.sandbox.exec(ExecSpec(shell=cmd, cwd=repo, timeout_s=self.hidden_timeout_s))
                if res.exit_code != 0:
                    tail = (res.stdout + res.stderr).strip()[-TAIL:]
                    failures.append(f"must_pass failed (exit {res.exit_code}): {cmd}\n{tail}")
            return self._measure(s, task, outcome, failures)
        finally:
            s.store.close()

    def _git(self, repo: Path, *args: str) -> str:
        r = self.proc.run(["git", *GIT_ID, *args], cwd=repo, timeout_s=60)
        if r.exit_code != 0:
            raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()[:300]}")
        return r.stdout

    def _materialize(self, task: GoldenTask, repo: Path) -> str:
        if repo.exists():
            raise FileExistsError(f"{repo} exists")
        shutil.copytree(task.repo_dir, repo)
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "--allow-empty", "-m", f"seed {task.id}")
        return self._git(repo, "rev-parse", "HEAD").strip()

    def _drive(self, orch: Orchestrator, s: Services, task: GoldenTask) -> Outcome:
        subject = task.spec.subject
        s.queue.enqueue(
            Job(
                id=new_id("J", self.clock.now()),
                project=PROJECT,
                subject=subject,
                role=task.spec.start_role,
                payload={"instructions": task.spec_text()},
                idempotency_key=f"eval:{subject}:{task.spec.start_role}",
            )
        )
        for _ in range(self.max_steps):
            leased = s.worker.work(orch, once=True)
            if _qa_done(s, subject):
                return "done"
            if s.store.events.list(kind=ev.ESCALATED, project=PROJECT, limit=1):
                return "human"
            if _cost(s) >= task.spec.budget_usd:
                return "budget"
            if leased == 0:
                return "stalled"
        return "max_steps"

    def _measure(self, s: Services, task: GoldenTask, outcome: Outcome, failures: list[str]) -> EvalResult:
        runs = s.store.runs.list(project=PROJECT)
        events = s.store.events.list(project=PROJECT)
        kinds = [e.kind for e in events]
        max_visits = sum(1 for e in events if e.kind == ev.ESCALATED and e.data.get("cause") == "max_visits")
        tokens = sum(
            r["input_tokens"] + r["output_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"]
            for r in runs
        )
        return EvalResult(
            task_id=task.id,
            passed=not failures,
            outcome=outcome,
            cost_usd=round(_cost(s), 6),
            tokens=tokens,
            rounds=len(runs),
            escalations=kinds.count(ev.ESCALATED),
            loop_kills=kinds.count(ev.RUN_KILLED) + max_visits,
            verify_fails=kinds.count(ev.AFTER_AGENT_FAILED),
            failures=failures,
        )


def _cost(s: Services) -> float:
    return float(sum(r["cost_usd"] or 0.0 for r in s.store.runs.list(project=PROJECT)))


def _qa_done(s: Services, subject: str) -> bool:
    return any(
        e.role == "qa" and e.data.get("status") == "done"
        for e in s.store.events.list(kind=ev.HANDOFF_ACCEPTED, project=PROJECT, subject=subject)
    )


def _matches(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)
