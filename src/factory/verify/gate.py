"""Anti-cheat + verify of one worktree against a pinned base sha → `GateOutcome` (hook and CLI)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from factory.models import Finding, GateOutcome
from factory.ports import Proc, Sandbox
from factory.verify import anticheat, changeset
from factory.verify.profile import Profile
from factory.verify.runner import VerifyReport, run_verify

PROTECTED_FILE = ".factory/protected.yaml"
SUMMARY_CHARS = 1200  # GateOutcome.summary ≤ 300 tokens


class VerifyConfig(BaseModel):
    """Config section `verify:`."""

    model_config = ConfigDict(extra="forbid")

    roles: list[str] = ["dev", "qa"]  # after_agent runs for these roles only
    collect_only_roles: list[str] = ["qa"]  # tests compiled/collected, not run (QA's verdict)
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


def protected_at(proc: Proc, worktree: Path, sha: str) -> list[str]:
    """Globs from `.factory/protected.yaml` as of `sha` (the agent cannot loosen its own rules)."""
    code, out = changeset.git(proc, worktree, "cat-file", "blob", f"{sha}:{PROTECTED_FILE}")
    return anticheat.load_protected(out) if code == 0 else []


def verify_worktree(
    *,
    sandbox: Sandbox,
    proc: Proc,
    worktree: Path,
    base_sha: str,
    profile: Profile,
    vcfg: VerifyConfig,
    log_dir: Path | None,
    protected: list[str] | None = None,
    allow_config: bool | list[str] = False,
    collect_only: bool = False,
    env: dict[str, str] | None = None,
) -> GateRun:
    globs = [*(protected or []), *protected_at(proc, worktree, base_sha)]
    cs = changeset.compute(proc, worktree, base_sha)
    ac = anticheat.check(cs, profile, protected=globs, allow_config=allow_config)
    report = run_verify(
        sandbox,
        worktree,
        profile,
        cs.paths,
        base_sha,
        log_dir=log_dir,
        network=vcfg.network,
        race=vcfg.race,
        env=env,
        tail_lines=vcfg.tail_lines,
        budget_tokens=vcfg.digest_tokens,
        use_repo_contract=vcfg.repo_contract,
        collect_only=collect_only,
    )
    lines = [f"✗ anticheat [{f.sev}] {f.msg}" for f in ac]
    digest = "\n".join([*lines, report.digest()])
    outcome = GateOutcome(
        passed=report.passed and not ac,
        findings=[*ac, *report.findings()],
        summary=digest[:SUMMARY_CHARS],
        details_path=log_dir,
    )
    return GateRun(outcome, report, ac, digest, globs)
