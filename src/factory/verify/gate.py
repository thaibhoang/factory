"""Anti-cheat + verify of one worktree against a pinned manifest → `GateOutcome` (hook and CLI)."""

from __future__ import annotations

import difflib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from factory.models import Finding, GateOutcome
from factory.ports import Sandbox
from factory.verify import anticheat, changeset
from factory.verify.changeset import ChangeSet, Manifest, ObjectStore
from factory.verify.globs import match_any
from factory.verify.profile import Profile, is_config
from factory.verify.runner import VerifyReport, run_verify

PROTECTED_FILE = ".factory/protected.yaml"
SUMMARY_CHARS = 1200  # GateOutcome.summary ≤ 300 tokens
# Files that can change what the checks do even when git-ignored: always tracked by the manifest.
RISKY = ("conftest.py", "*.pth", "sitecustomize.py", "usercustomize.py", "pytest.ini", "Makefile", "*.mk")


class VerifyConfig(BaseModel):
    """Config section `verify:`."""

    model_config = ConfigDict(extra="forbid")

    roles: list[str] = ["dev", "qa"]  # after_agent runs for these roles only
    collect_only_roles: list[str] = ["qa"]  # tests compiled/collected, not run (QA's verdict)
    protect_roles: list[str] = ["dev"]  # protected paths apply to these roles (QA writes acceptance tests)
    digest_tokens: int = 1200  # failure digest budget (all steps)
    tail_lines: int = 20  # generic parser: last N output lines
    network: Literal["none", "default"] = "none"
    race: bool = False  # go test -race
    repo_contract: bool = True  # use `make verify[-changed]` when the repo has it
    install_hooks: bool = False  # install the Claude Code guard hooks into the worktree before each run


@dataclass(frozen=True)
class GateRun:
    outcome: GateOutcome
    report: VerifyReport
    anticheat: list[Finding]
    digest: str
    protected: list[str]
    head: Manifest  # the worktree as checked (the next baseline when the run passed)


def dangerous(profile: Profile) -> changeset.PathPred:
    """Paths tracked even inside dirs git-ignored at pin time (same rule at pin and after the run)."""

    def pred(path: str) -> bool:
        return profile.is_test(path) or is_config(path, profile) or match_any(path, RISKY)

    return pred


def textual(profile: Profile) -> changeset.PathPred:
    """Never treated as binary (a NUL byte must not hide a new suppression)."""
    risky = dangerous(profile)
    return lambda path: risky(path) or match_any(path, profile.format_globs)


def protected_in(manifest: Manifest, store: ObjectStore) -> list[str]:
    """Globs of `.factory/protected.yaml` as pinned (the agent cannot loosen its own rules)."""
    e = manifest.files.get(PROTECTED_FILE)
    data = store.get(e.digest) if e is not None and e.mode == "file" else None
    return anticheat.load_protected(data.decode("utf-8", "replace")) if data else []


def write_patch(cs: ChangeSet, path: Path) -> Path:
    """Unified diff of the change set (git-ignored paths excluded), built from the stored base copies."""
    chunks = []
    for c in cs.changes:
        if changeset.under(c.path, cs.base.ignored):
            continue
        a, b = cs.base_text(c).splitlines(keepends=True), cs.head_text(c).splitlines(keepends=True)
        old = f"a/{c.path}" if c.base else "/dev/null"
        new = f"b/{c.path}" if c.head else "/dev/null"
        chunks.append(f"diff --git a/{c.path} b/{c.path}\n")
        chunks += [ln if ln.endswith("\n") else ln + "\n" for ln in difflib.unified_diff(a, b, old, new)]
    path.write_text("".join(chunks), encoding="utf-8")
    return path


def verify_worktree(
    *,
    sandbox: Sandbox,
    worktree: Path,
    base: Manifest,
    store: ObjectStore,
    profile: Profile,
    vcfg: VerifyConfig,
    log_dir: Path | None,
    protected: list[str] | None = None,
    allow_config: bool | list[str] = False,
    collect_only: bool = False,
    protect: bool = True,
    env: dict[str, str] | None = None,
    deps_root: Path | None = None,
    cache_root: Path | None = None,
) -> GateRun:
    globs = [*(protected or []), *protected_in(base, store)] if protect else []
    cs = changeset.compute(worktree, base, store, dangerous=dangerous(profile), always_text=textual(profile))
    ac = anticheat.check(cs, profile, protected=globs, allow_config=allow_config)
    patch_dir = log_dir or Path(tempfile.mkdtemp(prefix="verify-patch-"))
    patch_dir.mkdir(parents=True, exist_ok=True)
    report = run_verify(
        sandbox,
        worktree,
        profile,
        cs.paths,
        base.base_sha,
        log_dir=log_dir,
        network=vcfg.network,
        race=vcfg.race,
        env=env,
        tail_lines=vcfg.tail_lines,
        budget_tokens=vcfg.digest_tokens,
        use_repo_contract=vcfg.repo_contract,
        collect_only=collect_only,
        deps_root=deps_root,
        cache_root=cache_root,
        patch=write_patch(cs, patch_dir / "change.patch"),
    )
    lines = [f"✗ anticheat [{f.sev}] {f.msg}" for f in ac]
    digest = "\n".join([*lines, report.digest()])
    outcome = GateOutcome(
        passed=report.passed and not ac,
        findings=[*ac, *report.findings()],
        summary=digest[:SUMMARY_CHARS],
        details_path=log_dir,
    )
    return GateRun(outcome, report, ac, digest, globs, cs.head_manifest())
