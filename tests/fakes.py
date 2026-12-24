"""Fakes for the ports (ARCHITECTURE §4). Blocks may append their own fakes here."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from factory.config import FactoryConfig, config_from_dict
from factory.hooks import HookRegistry
from factory.models import Event, ExecResult
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services, build_services
from factory.store import Store
from factory.system import GitError

__all__ = [
    "FakeClock",
    "FakeGit",
    "FakeProc",
    "FakeRunner",
    "FakeTurn",
    "RecordingSink",
    "make_config",
    "make_services",
]

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self.t = start
        self.slept: list[float] = []

    def now(self) -> datetime:
        self.t += timedelta(microseconds=1)  # strictly increasing, keeps ordering deterministic
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += timedelta(seconds=s)

    def advance(self, s: float) -> None:
        self.t += timedelta(seconds=s)


ProcResponse = ExecResult | Callable[[list[str]], ExecResult]


class FakeProc:
    """Scripted by argv prefix: `proc.on(["git", "diff"], exit_code=1)`. Unmatched argv → exit 0."""

    def __init__(self) -> None:
        self.rules: list[tuple[tuple[str, ...], ProcResponse]] = []
        self.calls: list[dict[str, Any]] = []

    def on(
        self,
        prefix: list[str],
        response: ProcResponse | None = None,
        *,
        exit_code: int = 0,
        stdout: str = "",
        stderr: str = "",
    ) -> FakeProc:
        self.rules.insert(
            0,
            (
                tuple(prefix),
                response or ExecResult(cmd=prefix, exit_code=exit_code, stdout=stdout, stderr=stderr),
            ),
        )
        return self

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        stdin: str | None = None,
    ) -> ExecResult:
        self.calls.append(
            {"argv": list(argv), "cwd": cwd, "env": env, "timeout_s": timeout_s, "stdin": stdin}
        )
        for prefix, resp in self.rules:
            if tuple(argv[: len(prefix)]) == prefix:
                r = resp(argv) if callable(resp) else resp
                return r.model_copy(update={"cmd": list(argv)})
        return ExecResult(cmd=list(argv), exit_code=0)


@dataclass
class FakeGit:
    diffs: dict[str, str] = field(default_factory=dict)  # str(cwd) -> diff text
    changed: dict[str, list[str]] = field(default_factory=dict)
    branch: str = "main"
    worktrees: list[tuple[Path, str, str]] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    conflicts: set[str] = field(default_factory=set)  # branches whose merge_no_ff raises GitError
    aborts: list[Path] = field(default_factory=list)

    def worktree_add(self, repo: Path, path: Path, branch: str, base: str) -> None:
        path.mkdir(parents=True, exist_ok=True)
        self.worktrees.append((path, branch, base))

    def worktree_attach(self, repo: Path, path: Path, branch: str) -> None:
        path.mkdir(parents=True, exist_ok=True)
        self.worktrees.append((path, branch, branch))

    def worktree_remove(self, repo: Path, path: Path) -> None:
        self.worktrees = [w for w in self.worktrees if w[0] != path]

    def diff(self, cwd: Path, base: str) -> str:
        return self.diffs.get(str(cwd), "")

    def changed_files(self, cwd: Path, base: str) -> list[str]:
        return list(self.changed.get(str(cwd), []))

    def rev_parse(self, cwd: Path, ref: str) -> str:
        return f"{len(self.commits):040x}"

    def commit_all(self, cwd: Path, message: str) -> str | None:
        self.commits.append(message)
        return self.rev_parse(cwd, "HEAD")

    def merge_no_ff(self, cwd: Path, branch: str, message: str) -> str:
        if branch in self.conflicts:
            raise GitError(f"merge conflict with {branch}")
        return self.commit_all(cwd, message) or ""

    def merge_abort(self, cwd: Path) -> None:
        self.aborts.append(cwd)

    def current_branch(self, cwd: Path) -> str:
        return self.branch


class RecordingSink:
    """Records events; forwards to `inner` when given (e.g. a StoreEventSink)."""

    def __init__(self, inner: Any = None) -> None:
        self.events: list[Event] = []
        self.inner = inner

    def emit(self, e: Event) -> None:
        self.events.append(e)
        if self.inner is not None:
            self.inner.emit(e)

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]


def make_config(tmp_path: Path, **user: Any) -> FactoryConfig:
    """Config with one project `demo` at tmp_path/repo (created) and state under tmp_path/state."""
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    data: dict[str, Any] = {
        "state_dir": str(tmp_path / "state"),
        "projects": {"demo": {"repo_path": str(repo), "stack": "go", "approve_spec": False}},
    }
    data.update(user)
    return config_from_dict(data, base_dir=tmp_path)


def make_services(tmp_path: Path, cfg: FactoryConfig | None = None, **overrides: Any) -> Services:
    """Services over fakes (clock, proc, git, runner) and a real SQLite store in tmp_path."""
    cfg = cfg or make_config(tmp_path)
    overrides.setdefault("clock", FakeClock())
    overrides.setdefault("proc", FakeProc())
    overrides.setdefault("git", FakeGit())
    overrides.setdefault("runner", FakeRunner())
    overrides.setdefault("hooks", HookRegistry())
    if "store" not in overrides:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        overrides["store"] = Store.open(cfg.db_path)
    return build_services(cfg, **overrides)
