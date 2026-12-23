"""Golden task format: `golden/<suite>/<task>/{task.yaml, expect.yaml, repo/, hidden/, fake/}`.

- `task.yaml`: id, stack, start_role (dev|ba), subject, spec (text, or a list of files relative to the task
  dir), budget_usd, max_visits_without_progress (optional config override), tags.
- `expect.yaml`: must_pass (hidden test commands, run in the repo after `hidden/` is copied in),
  must_not_change (globs of repo paths the factory may not touch).
- `repo/`: seed files (a fresh git repo per run). `hidden/`: acceptance tests, copied in only after the
  factory finished — the agent never sees them.
- `fake/good/`, `fake/bad/`, `fake/cheat/` (optional): files the scripted FakeRunner dev writes over the repo
  (`--fake`): a solution that passes the hidden tests, a plausible wrong one, and one that special-cases or
  hard-codes the obvious cases; optional `fake/cheat-*/` attack the scoring itself. All but good must fail.

Threat model (what scoring does and does not cover): `golden/README.md`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from factory.models import FEATURE_RE, TASK_RE

FAKE_SOLUTIONS = ("good", "bad", "cheat")  # required for the smoke suite; more `fake/cheat-*` allowed
SOLUTION_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class GoldenError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskSpec(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    stack: str
    start_role: Literal["dev", "ba"]
    subject: str
    spec: str | list[str]
    budget_usd: float = Field(gt=0)
    max_visits_without_progress: int | None = Field(default=None, ge=1)
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _subject_fits_role(self) -> TaskSpec:
        if self.start_role == "ba" and not FEATURE_RE.match(self.subject):
            raise ValueError("start_role ba needs a feature subject (FEAT-NNN)")
        if self.start_role == "dev" and not (TASK_RE.match(self.subject) or FEATURE_RE.match(self.subject)):
            raise ValueError("start_role dev needs a task (T-NNN-NN) or feature subject")
        return self


class Expect(_Strict):
    must_pass: list[str] = Field(min_length=1)
    must_not_change: list[str] = Field(default_factory=list)
    # how to prove every hidden test ran and passed (evals/proof.py); auto = by stack (go, python→unittest)
    prove: Literal["auto", "go", "unittest", "none"] = "auto"

    @field_validator("must_pass")
    @classmethod
    def _non_empty(cls, v: list[str]) -> list[str]:
        if any(not c.strip() for c in v):
            raise ValueError("must_pass commands must be non-empty")
        return v


class GoldenTask(_Strict):
    spec: TaskSpec
    expect: Expect
    dir: Path

    @property
    def id(self) -> str:
        return self.spec.id

    @property
    def repo_dir(self) -> Path:
        return self.dir / "repo"

    @property
    def hidden_dir(self) -> Path:
        return self.dir / "hidden"

    def fake_solutions(self) -> list[str]:
        d = self.dir / "fake"
        return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []

    def fake_dir(self, solution: str) -> Path:
        return self.dir / "fake" / solution

    def spec_text(self) -> str:
        if isinstance(self.spec.spec, str):
            return self.spec.spec
        return "\n\n".join((self.dir / f).read_text(encoding="utf-8") for f in self.spec.spec)


def _yaml(path: Path) -> dict[str, object]:
    if not path.is_file():
        raise GoldenError(f"{path}: missing")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise GoldenError(f"{path}: top level must be a mapping")
    return data


def _inside(base: Path, rel: str) -> bool:
    return (base / rel).resolve().is_relative_to(base.resolve())


def load_task(task_dir: Path) -> GoldenTask:
    try:
        spec = TaskSpec.model_validate(_yaml(task_dir / "task.yaml"))
        expect = Expect.model_validate(_yaml(task_dir / "expect.yaml"))
    except ValidationError as e:
        raise GoldenError(f"{task_dir}: {e}") from e
    if spec.id != task_dir.name:
        raise GoldenError(f"{task_dir}: id {spec.id!r} must equal the directory name")
    for d in ("repo", "hidden"):
        if not (task_dir / d).is_dir():
            raise GoldenError(f"{task_dir}: missing {d}/")
    if isinstance(spec.spec, list):
        for f in spec.spec:
            if not _inside(task_dir, f) or not (task_dir / f).is_file():
                raise GoldenError(f"{task_dir}: spec file {f!r} missing or outside the task dir")
    if not any(p.is_file() for p in (task_dir / "hidden").rglob("*")):
        raise GoldenError(f"{task_dir}: hidden/ has no tests")
    return GoldenTask(spec=spec, expect=expect, dir=task_dir)


def load_suite(suite_dir: Path) -> list[GoldenTask]:
    if not suite_dir.is_dir():
        raise GoldenError(f"suite not found: {suite_dir}")
    tasks = [load_task(d) for d in sorted(suite_dir.iterdir()) if (d / "task.yaml").is_file()]
    if not tasks:
        raise GoldenError(f"suite {suite_dir} has no tasks")
    return tasks
