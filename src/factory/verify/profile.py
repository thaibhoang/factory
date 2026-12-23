"""Stack profiles (`factory/profiles/<name>.yaml`) and the repo contract (`make verify[-changed]`)."""

from __future__ import annotations

import os
import re
import shlex
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from factory.verify.globs import match, match_any

# Verify configuration every stack protects (changes → anticheat major unless the payload allows them).
COMMON_CONFIG_GLOBS = (
    ".factory/**",
    ".github/workflows/**",
    ".gitlab-ci.yml",
    ".circleci/**",
    "Jenkinsfile",
    ".pre-commit-config.yaml",
    ".claude/**",
)
SKIP_DIRS = frozenset({".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", "dist", "build"})


class Step(BaseModel):
    """One check. `cmd` is a shell string; placeholders (shell-quoted on substitution):
    `{files}` changed files matching `files`, `{tests}` related test files, `{packages}` Go-style `./dir`
    of `{files}`, `{base}` base sha, `{race}` `-race` when enabled. With `scope: changed`, an empty
    placeholder list skips the step. `when`: shell condition; a non-zero exit skips the step (warned)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    cmd: str
    scope: Literal["all", "changed"] = "all"
    timeout_s: float = 300
    required: bool = True
    parser: str = "generic"
    files: tuple[str, ...] = ()
    when: str | None = None
    ok_codes: tuple[int, ...] = (0,)


class Profile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    steps: tuple[Step, ...]
    format: str | None = None  # formatter for one file: `{file}`
    format_globs: tuple[str, ...] = ()
    test_globs: tuple[str, ...] = ()
    skip_markers: tuple[str, ...] = ()  # regexes over added test lines
    assert_patterns: tuple[str, ...] = ()  # regexes counted per test file
    config_globs: tuple[str, ...] = Field(default=())  # stack's verify/lint config, on top of COMMON

    def is_test(self, path: str) -> bool:
        return match_any(path, self.test_globs)


PROFILE_NAMES = ("go", "python", "rails", "ts")


@cache
def load_profile(name: str) -> Profile:
    if name not in PROFILE_NAMES:
        raise ValueError(f"unknown verify profile {name!r} (known: {', '.join(PROFILE_NAMES)})")
    text = resources.files("factory").joinpath("profiles", f"{name}.yaml").read_text(encoding="utf-8")
    return Profile.model_validate(yaml.safe_load(text))


def detect_profile(worktree: Path) -> str | None:
    for marker, name in (
        ("go.mod", "go"),
        ("Gemfile", "rails"),
        ("package.json", "ts"),
        ("pyproject.toml", "python"),
        ("setup.py", "python"),
    ):
        if (worktree / marker).is_file():
            return name
    return None


def repo_contract(worktree: Path) -> Step | None:
    """The repo's own `make verify-changed BASE=…` (preferred) or `make verify`, if the Makefile has them."""
    mk = worktree / "Makefile"
    if not mk.is_file():
        return None
    text = mk.read_text(encoding="utf-8", errors="replace")
    if re.search(r"^verify-changed\s*:", text, re.M):
        return Step(name="make-verify-changed", cmd="make verify-changed BASE={base}", timeout_s=1800)
    if re.search(r"^verify\s*:", text, re.M):
        return Step(name="make-verify", cmd="make verify", timeout_s=1800)
    return None


def walk_files(worktree: Path, limit: int = 20000) -> list[str]:
    """Repo-relative files, skipping dependency/VCS dirs (bounded)."""
    out: list[str] = []
    for root, dirs, files in os.walk(worktree):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        rel = Path(root).relative_to(worktree)
        for f in sorted(files):
            out.append((rel / f).as_posix())
            if len(out) >= limit:
                return out
    return out


def related_tests(worktree: Path, profile: Profile, changed: list[str]) -> list[str]:
    """Changed test files plus test files whose name contains the stem of a changed source file."""
    existing = [c for c in changed if (worktree / c).is_file()]
    tests = {c for c in existing if profile.is_test(c)}
    stems = {Path(c).stem.split(".")[0] for c in existing if not profile.is_test(c)}
    stems.discard("")
    if stems:
        for f in walk_files(worktree):
            if profile.is_test(f) and any(re.search(rf"(^|[_.-]){re.escape(s)}([_.-]|$)", Path(f).name)
                                          for s in stems):
                tests.add(f)
    return sorted(tests)


def render(step: Step, worktree: Path, profile: Profile, changed: list[str], base_sha: str, race: bool
           ) -> str | None:
    """The step's shell command, or None when a `scope: changed` step has nothing to run on."""
    files = [c for c in changed if (worktree / c).is_file() and (not step.files or match_any(c, step.files))]
    values: dict[str, list[str]] = {"files": files}
    if "{packages}" in step.cmd:
        values["packages"] = sorted({"./" + str(Path(f).parent) if "/" in f else "." for f in files})
    if "{tests}" in step.cmd:
        values["tests"] = related_tests(worktree, profile, changed)
    cmd = step.cmd.replace("{base}", shlex.quote(base_sha)).replace("{race}", "-race" if race else "")
    for key, vals in values.items():
        token = "{" + key + "}"
        if token not in cmd:
            continue
        if step.scope == "changed" and not vals:
            return None
        cmd = cmd.replace(token, " ".join(shlex.quote(v) for v in vals))
    return cmd


def is_config(path: str, profile: Profile) -> bool:
    return match_any(path, COMMON_CONFIG_GLOBS) or match_any(path, profile.config_globs)


__all__ = ["Profile", "Step", "detect_profile", "is_config", "load_profile", "match", "repo_contract"]
