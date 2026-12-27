"""Stack profiles (`factory/profiles/<name>.yaml`) and the repo contract (`make verify[-changed]`)."""

from __future__ import annotations

import os
import re
import shlex
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from factory.verify.globs import match_any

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
    `{files}` changed files matching `files`, `{tests}` related test files (also matching `files`),
    `{packages}` Go-style `./dir` of `{files}`, `{base}` base sha, `{race}` `-race` when enabled. With
    `scope: changed`, an empty
    placeholder list skips the step. `when`: shell condition; a non-zero exit skips the step (warned).
    `kind: test` steps run the tests; for collect-only roles (qa) they run `collect` instead (compile/collect
    the tests without running them) or are skipped when it is unset. `evidence`: regex that must match the
    output of a test run that had input (a group, if any, must be a count > 0): exit 0 alone is not a pass.
    `{patch}`: path of a unified diff of the change set (built by the factory, not by git)."""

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
    kind: Literal["check", "test"] = "check"
    collect: str | None = None
    evidence: str | None = None


class Deps(BaseModel):
    """How the factory rebuilds dependencies from lockfiles into a factory-owned dir (`$VERIFY_DEPS`, keyed by
    the lockfile contents) instead of using the worktree's. `install` runs once per key (network allowed);
    `link`: worktree path replaced by a symlink to `$VERIFY_DEPS/<link>` (if installed) before the checks;
    `env`: added to every check when installed (`{deps}` = the dir). No lockfile but a `requires` file →
    the check fails."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lockfiles: tuple[str, ...]
    install: str
    requires: tuple[str, ...] = ()
    link: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 1800


class TamperRule(BaseModel):
    """A changed file (vs the pin; protected files compared with their pristine copies are exempt) that
    matches more often than at the pin → major `anticheat:tamper-<name>`.
    `pattern`: regex per line, comments blanked (`raw`: on the raw text); `whole`: regex over the whole text
    (true now, false at the pin). `changed`: any change to a matching file counts (no pattern).
    Rules only look at code files (`format_globs`) unless `glob` is set.
    `files`: test / nontest (not matching test globs) / source (nontest and outside `test_areas`) / any;
    `glob`: only these paths; `exempt`: skip files whose text matches; `protected_pkg`: only files in a
    directory that holds protected test files; `protected_scope`: only files in such a directory or an
    ancestor of one (a conftest.py that the protected tests load)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    msg: str
    pattern: str | None = None
    raw: bool = False
    whole: bool = False
    changed: bool = False
    files: Literal["any", "test", "nontest", "source"] = "any"
    glob: str | None = None
    exempt: str | None = None
    protected_pkg: bool = False
    protected_scope: bool = False


class TestRequire(BaseModel):
    """A changed test file containing `when` must also contain `require` (comments blanked)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    when: str
    require: str
    msg: str


class SectionRule(BaseModel):
    """A file whose verify config lives in some sections only (pyproject `[tool.ruff]`, package.json `jest`).
    A change is config when the section owning a changed line matches `sections`, or the line matches
    `lines`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    glob: str
    header: str | None = None  # regex with one group: the section name
    sections: str | None = None
    lines: str | None = None


class CommentRule(BaseModel):
    """Comment syntax of the files matching `globs`, in a profile that covers several languages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    globs: tuple[str, ...]
    line: tuple[str, ...] = ()
    block: tuple[tuple[str, str], ...] = ()


class Profile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    steps: tuple[Step, ...]
    format: str | None = None  # formatter for one file: `{file}`
    format_globs: tuple[str, ...] = ()
    test_globs: tuple[str, ...] = ()
    # Counted over whole test files, base vs head. skip_markers/assert_patterns see code with comments
    # blanked; raw_skip_markers (directives such as `//go:build ignore`) and suppress_patterns see raw text.
    skip_markers: tuple[str, ...] = ()
    raw_skip_markers: tuple[str, ...] = ()
    # raw skip markers a NEW test file may carry (tests that need a service the sandbox lacks). Such tests are
    # not run by verify: the profile needs a step that compiles them, and a human runs them before merging.
    # Adding one to an existing or moved test file is still a skip.
    new_file_skips: tuple[str, ...] = ()
    assert_patterns: tuple[str, ...] = ()
    suppress_patterns: tuple[str, ...] = ()  # inline lint/type suppressions, any changed file
    line_comments: tuple[str, ...] = ()
    block_comments: tuple[tuple[str, str], ...] = ()
    comment_rules: tuple[CommentRule, ...] = ()  # the first match wins over the two above
    config_globs: tuple[str, ...] = Field(default=())  # stack's verify/lint config, on top of COMMON
    config_sections: tuple[SectionRule, ...] = ()
    lockfiles: tuple[str, ...] = ()  # dependency pins: changes are config (major unless allowed)
    # Build output an agent may leave behind (git-ignored dirs, e.g. `.next`): deleted before the checks, like
    # the worktree's own copy of `deps.link`, so it is neither a change nor an input of a check.
    generated: tuple[str, ...] = ()
    test_requires: tuple[TestRequire, ...] = ()
    # Static tamper detector (see TamperRule): code that can end the test process or reach into the test
    # runner. A cheap layer against in-process tampering; gate_code reviewing the diff is the backstop.
    tamper: tuple[TamperRule, ...] = ()
    # test support files the proof copy takes from the pin (agent-added/changed ones never run there)
    proof_support: tuple[str, ...] = ()
    # dirs of test code that do not match test_globs (helpers): `files: source` tamper rules skip them
    test_areas: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)  # every check; `{cache}` = factory cache dir
    deps: Deps | None = None

    def is_test(self, path: str) -> bool:
        return match_any(path, self.test_globs)

    def comments(self, path: str) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """(line, block) comment syntax of a file."""
        rule = next((r for r in self.comment_rules if match_any(path, r.globs)), None)
        return (rule.line, rule.block) if rule else (self.line_comments, self.block_comments)


PROFILE_NAMES = ("finamate", "go", "python", "python-ts", "rails", "ts")


@cache
def load_profile(name: str) -> Profile:
    if name not in PROFILE_NAMES:
        raise ValueError(f"unknown verify profile {name!r} (known: {', '.join(PROFILE_NAMES)})")
    return Profile.model_validate(_profile_data(name))


def _profile_data(name: str) -> dict[str, Any]:
    """The file's data. `extends: [a, b]`: lists of a and b are joined; the file's own keys replace them."""
    text = resources.files("factory").joinpath("profiles", f"{name}.yaml").read_text(encoding="utf-8")
    own: dict[str, Any] = yaml.safe_load(text)
    out: dict[str, Any] = {}
    for parent in own.pop("extends", ()):
        for k, v in _profile_data(parent).items():
            out[k] = [*out[k], *v] if isinstance(v, list) and k in out else v
    return {**out, **own}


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
    targets = make_targets(text)
    if "verify-changed" in targets:
        return Step(name="make-verify-changed", cmd="make verify-changed BASE={base}", timeout_s=1800)
    if "verify" in targets:
        return Step(name="make-verify", cmd="make verify", timeout_s=1800)
    return None


_RULE = re.compile(r"^([^\s:#=][^:#=]*?)\s*::?(?![=])", re.M)


def make_targets(text: str) -> set[str]:
    """Rule targets of a Makefile (`a b: deps` → {a, b}; `x := 1` is a variable, not a rule)."""
    return {t for m in _RULE.finditer(text) for t in m.group(1).split()}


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


def _stem_in(stem: str, name: str) -> bool:
    return re.search(rf"(^|[_.-]){re.escape(stem)}([_.-]|$)", name) is not None


def related_tests(worktree: Path, profile: Profile, changed: list[str]) -> list[str]:
    """Changed test files plus test files whose name contains the stem of a changed source file."""
    existing = [c for c in changed if (worktree / c).is_file()]
    tests = {c for c in existing if profile.is_test(c) and not is_helper(c)}
    stems = {Path(c).stem.split(".")[0] for c in existing if not profile.is_test(c)}
    stems.discard("")
    if stems:
        for f in walk_files(worktree):
            name = Path(f).name
            if profile.is_test(f) and not is_helper(f) and any(_stem_in(s, name) for s in stems):
                tests.add(f)
    return sorted(tests)


def is_helper(path: str) -> bool:
    """Test-support files that are not test files to pass to a runner (pytest's conftest.py)."""
    return path.rsplit("/", 1)[-1] == "conftest.py"


def _arg(v: str) -> str:
    """Shell-quoted path; `./` keeps a file named like an option (`--config=x`) from being read as one."""
    return shlex.quote(v if v.startswith(("./", "/")) or v == "." else "./" + v)


def render(
    step: Step,
    worktree: Path,
    profile: Profile,
    changed: list[str],
    base_sha: str,
    race: bool,
    collect: bool = False,
    patch: Path | None = None,
) -> str | None:
    """The step's shell command, or None when a `scope: changed` step has nothing to run on (or a test step
    has no `collect` command in collect mode)."""
    template = step.cmd
    if collect and step.kind == "test":
        if not step.collect:
            return None
        template = step.collect
    files = [c for c in changed if (worktree / c).is_file() and (not step.files or match_any(c, step.files))]
    values: dict[str, list[str]] = {"files": files}
    if "{packages}" in template:
        values["packages"] = sorted({"./" + str(Path(f).parent) if "/" in f else "." for f in files})
    if "{tests}" in template:
        tests = related_tests(worktree, profile, changed)
        values["tests"] = [t for t in tests if not step.files or match_any(t, step.files)]
    if "{patch}" in template:
        if patch is None:
            return None
        template = template.replace("{patch}", shlex.quote(str(patch)))
    cmd = template.replace("{base}", shlex.quote(base_sha)).replace("{race}", "-race" if race else "")
    for key, vals in values.items():
        token = "{" + key + "}"
        if token not in cmd:
            continue
        if step.scope == "changed" and not vals:
            return None
        cmd = cmd.replace(token, " ".join(_arg(v) for v in vals))
    return cmd


def is_config(path: str, profile: Profile) -> bool:
    return (
        match_any(path, COMMON_CONFIG_GLOBS)
        or match_any(path, profile.config_globs)
        or match_any(path, profile.lockfiles)
    )


__all__ = [
    "Deps",
    "Profile",
    "SectionRule",
    "Step",
    "detect_profile",
    "is_config",
    "load_profile",
    "repo_contract",
]
