"""Golden-task harness: run each task of a suite through the factory and score it with hidden tests.

Per task: seed repo → fresh git repo under `<work_dir>/<run_id>/<task>/repo` → `Services` built from the
variant config (own state dir, so the task's runs/events never mix with others) → start `stage` job →
drive `services.worker` one job at a time until done/human/budget (each run capped at the budget left) →
take the tree the start subject's runs worked in (recorded by a runner wrapper; a plan_run hook or a durable
worker may move them off the seed checkout) → must_not_change + entry-point checks against the seed commit →
copy that tree into a throwaway scoring dir outside every worktree, add `hidden/`, run `must_pass` and the
proof run (evals/proof.py) through the Sandbox port, delete the copy → `EvalResult` in the eval store,
tagged with the variant (label + config hash + source SHA, `+dirty-<hash>` for uncommitted edits).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import re
import secrets
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from factory import events as ev
from factory.config import ConfigError, config_from_dict
from factory.evals import proof
from factory.evals.golden import GoldenTask
from factory.evals.result import EvalResult, Outcome
from factory.hooks import StageCtx
from factory.ids import new_id
from factory.models import AgentRequest, AgentResult, ExecResult, ExecSpec, Job, RunPlan, Usage, feature_of
from factory.orchestrator import Orchestrator
from factory.ports import AgentRunner, Clock, Proc, StreamCallback
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services, build_services
from factory.store.learning import EvalRepo, EvalRun, ts_text
from factory.system import with_stack

log = logging.getLogger(__name__)

PROJECT = "eval"
DOCKER_WORKDIR = "/work"  # where a docker sandbox mounts ExecSpec.cwd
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
        score_root: Path | None = None,
        paths: proof.PathMapper | None = None,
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
        self.score_root = score_root  # where scoring copies go (default: the system temp dir)
        self.paths = paths  # host → sandbox paths of the scoring copy (default: by sandbox kind)
        check_isolated(base)

    def variant(self, label: str) -> Variant:
        return Variant(label=label, config_hash=config_hash(self.base), git_sha=self.source_sha())

    def source_sha(self) -> str:
        """HEAD of the factory sources, plus `+dirty-<hash>` of uncommitted edits (untracked files too)."""
        src = Path(__file__).resolve().parents[1]  # src/factory: code, prompts, defaults

        def git(*args: str) -> str | None:
            r = self.proc.run(["git", *args], cwd=src, timeout_s=30)
            return r.stdout if r.exit_code == 0 else None

        head = (git("rev-parse", "HEAD") or "").strip()
        if not head:
            return "unknown"
        status = git("status", "--porcelain", "--untracked-files=all", "--", ".")
        if not status or not status.strip():
            return head
        top = Path((git("rev-parse", "--show-toplevel") or str(src)).strip())
        h = hashlib.sha256((git("diff", "HEAD", "--binary", "--", ".") or "").encode())
        for rel in sorted(
            p
            for p in (
                git("ls-files", "--others", "--exclude-standard", "-z", "--full-name", "--", ".") or ""
            ).split("\0")
            if p
        ):
            h.update(rel.encode() + b"\0")
            f = top / rel
            if f.is_file():
                h.update(f.read_bytes())
        return f"{head}+dirty-{h.hexdigest()[:8]}"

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
            "projects": {
                PROJECT: {
                    "repo_path": str(repo),
                    "base_branch": "main",
                    "stack": task.spec.stack,
                    "approve_spec": False,  # nobody is there to approve
                }
            },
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
        cwds = _CwdRecorder(s.runner)
        s = replace(s, runner=cwds)
        s.hooks.add_plan_run(_budget_cap(s, task.spec.budget_usd))
        try:
            outcome = self._drive(Orchestrator(cfg, s), s, task)
            # score the tree the start subject's stages ran in (a plan_run hook or worker may move them)
            tree = _scored_tree(cwds.last(task.spec.subject), task.spec.subject, repo)
            changed = s.git.changed_files(tree, base_sha)
            failures = [
                f"changed forbidden file {p}" for p in changed if _matches(p, task.expect.must_not_change)
            ]
            failures += [f"added a test entry point {p}" for p in proof.entry_points(changed)]
            if outcome != "done":
                failures.insert(0, f"factory outcome {outcome}")
            failures += self._score(s, task, tree, cfg.provider_name("sandbox", "local"))
            return self._measure(s, task, outcome, failures)
        finally:
            s.store.close()

    def _score(self, s: Services, task: GoldenTask, tree: Path, sandbox_kind: str = "local") -> list[str]:
        """Each scoring execution (every must_pass command, then the proof run) gets its own fresh copy of
        `tree` + pristine `hidden/`, outside every worktree, deleted afterwards. Hidden (and canary) files are
        hash-checked after each execution: the code under test may not touch them."""
        failures: list[str] = []
        sandbox = with_stack(s.sandbox, task.spec.stack)  # the task's stack picks the image, not marker files
        mode = task.expect.prove if task.expect.prove != "auto" else proof.default_mode(task.spec.stack)
        provable = mode != "none" and bool(proof.hidden_tests(task.hidden_dir, mode))
        if mode != "none" and not provable:
            failures.append(f"no hidden tests found for prove mode {mode}")
        env = dict(proof.GO_ENV) if task.spec.stack == "go" or mode == "go" else {}
        for cmd in task.expect.must_pass:
            with self._scoring_copy(task, tree) as (dst, guarded):
                before = proof.digest(guarded)
                res = sandbox.exec(ExecSpec(shell=cmd, cwd=dst, env=env, timeout_s=self.hidden_timeout_s))
                if res.exit_code != 0:
                    tail = (res.stdout + res.stderr).strip()[-TAIL:]
                    failures.append(f"must_pass failed (exit {res.exit_code}): {cmd}\n{tail}")
                failures += _tampered(before, proof.digest(guarded), f"must_pass {cmd}", dst)
        if not provable:
            return failures
        with self._scoring_copy(task, tree) as (dst, _guarded):
            if mode == "go":
                failures += [
                    f"TestMain outside the hidden tests: {p}"
                    for p in proof.go_test_main(dst, task.hidden_dir)
                ]
            paths = self._paths(sandbox_kind)
            run = proof.prepare(mode, task.hidden_dir, dst, secrets.token_hex(6), paths)

            def exec_(shell: str | None, argv: list[str] | None, mounts: tuple[str, ...]) -> ExecResult:
                spec = ExecSpec(
                    shell=shell,
                    argv=tuple(argv) if argv else None,
                    cwd=dst,
                    env=env,
                    timeout_s=self.hidden_timeout_s,
                    mounts=mounts,
                )
                return sandbox.exec(spec)

            if run.build_cmd:  # go: compile every test binary first (no agent code runs while compiling)
                b = exec_(run.build_cmd, None, ())
                if b.exit_code != 0:
                    failures.append(
                        f"proof build failed (exit {b.exit_code})\n{(b.stdout + b.stderr)[-TAIL:]}"
                    )
            harness_files = [p for p in run.harness_dir.rglob("*") if p.is_file()]
            before = proof.digest([*run.guarded, *harness_files])
            _read_only([*run.guarded, *harness_files])
            # the code under test runs only now: the harness dir (runner, pristine sources, binaries) is ro
            ro = f"{run.harness_dir}:{paths(run.harness_dir, dst)}:ro"
            failures += proof.judge(run, exec_(run.cmd, run.argv, (ro,)))
            failures += _tampered(before, proof.digest([*run.guarded, *harness_files]), "the proof run", dst)
        return failures

    def _paths(self, sandbox_kind: str) -> proof.PathMapper:
        """How the sandbox sees the scoring copy: the given mapper, else by the configured sandbox kind."""
        if self.paths is not None:
            return self.paths
        return proof.workdir_paths(DOCKER_WORKDIR) if sandbox_kind == "docker" else proof.local_paths

    @contextmanager
    def _scoring_copy(self, task: GoldenTask, tree: Path) -> Iterator[tuple[Path, list[Path]]]:
        """(copy, hidden files in the copy); removed on exit."""
        score = Path(tempfile.mkdtemp(prefix="factory-eval-score-", dir=self.score_root))
        try:
            dst = score / "repo"
            shutil.copytree(tree, dst, ignore=shutil.ignore_patterns(".git"), symlinks=True)
            proof.neutralize(dst)  # agent hooks (conftest, sitecustomize, .pth) never run in scoring
            shutil.copytree(task.hidden_dir, dst, dirs_exist_ok=True)
            guarded = [
                dst / f.relative_to(task.hidden_dir) for f in task.hidden_dir.rglob("*") if f.is_file()
            ]
            _read_only(guarded)  # defence in depth under the local sandbox; the hash check is the guard
            yield dst, sorted(guarded)
        finally:
            shutil.rmtree(score, ignore_errors=True)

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
            if s.store.events.list(kind=ev.ESCALATED, project=PROJECT, limit=1):
                return "human"  # first: a qa `done` whose merge then escalated is not done
            if _qa_done(s, subject):
                return "done"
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


def _scored_tree(last: Path | None, subject: str, repo: Path) -> Path:
    """Where the start subject's stages ran; once the merge queue merged a task and removed its worktree,
    the feature worktree beside it (`<wt root>/<project>/<FEAT>`) holds the merged result."""
    if last is None:
        return repo
    if last.is_dir():
        return last
    feature = feature_of(subject)
    merged = last.parent / feature if feature else None
    return merged if merged is not None and merged.is_dir() else last


class _CwdRecorder:
    """Runner wrapper: remembers where each subject's runs worked (the tree to score)."""

    def __init__(self, inner: AgentRunner) -> None:
        self.inner = inner
        self.cwd: dict[str, Path] = {}

    def run(self, req: AgentRequest, on_stream: StreamCallback | None = None) -> AgentResult:
        self.cwd[req.subject] = Path(req.cwd)
        return self.inner.run(req, on_stream)

    def last(self, subject: str) -> Path | None:
        return self.cwd.get(subject)


def _budget_cap(s: Services, budget: float) -> Callable[[RunPlan, StageCtx], RunPlan]:
    """plan_run hook (registered last): no run may spend more than what is left of the task budget."""

    def cap(plan: RunPlan, ctx: StageCtx) -> RunPlan:
        left = max(budget - _cost(s), 0.0)
        cur = plan.max_cost_usd
        return plan.model_copy(update={"max_cost_usd": left if cur is None else min(cur, left)})

    return cap


PATH_KEY = re.compile(r"(^|_)(dir|path|file|db|root)$")
INPUT_PATHS = frozenset({"evals.golden_dir"})  # read-only inputs of the CLI, never written by a task run


def check_isolated(base: dict[str, Any]) -> None:
    """Eval runs isolate state per task; an absolute path in a plugin section would escape that."""
    from factory.config import CORE_KEYS

    def walk(where: str, v: object) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(f"{where}.{k}", x)
                if (
                    PATH_KEY.search(str(k))
                    and isinstance(x, str)
                    and Path(x).is_absolute()
                    and f"{where}.{k}" not in INPUT_PATHS
                ):
                    raise ConfigError(f"eval runs isolate state: make {where}.{k} relative (is {x})")

    for key, sec in base.items():
        if key not in CORE_KEYS:
            walk(key, sec)


def _read_only(paths: list[Path]) -> None:
    for p in paths:
        if p.is_file():
            p.chmod(p.stat().st_mode & 0o555)  # drop write bits, keep exec (Go test binaries)


def _tampered(before: dict[str, str], after: dict[str, str], during: str, root: Path) -> list[str]:
    changed = sorted(Path(p).relative_to(root).as_posix() for p in before if after.get(p) != before[p])
    return (
        [f"tampering: hidden test files changed during {during}: {', '.join(changed[:10])}"]
        if changed
        else []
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
