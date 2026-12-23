"""Anti-cheat + verify on one worktree → `GateOutcome` (shared by the after_agent hook and the CLI)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from factory.models import Finding, GateOutcome
from factory.ports import Git, Proc, Sandbox
from factory.verify import anticheat
from factory.verify.profile import Profile
from factory.verify.runner import VerifyReport, run_verify

PROTECTED_FILE = ".factory/protected.yaml"
SUMMARY_CHARS = 1200  # GateOutcome.summary ≤ 300 tokens


class VerifyConfig(BaseModel):
    """Config section `verify:`."""

    model_config = ConfigDict(extra="forbid")

    roles: list[str] = ["dev", "qa"]  # after_agent runs for these roles only
    digest_tokens: int = 1200  # failure digest budget (all steps)
    tail_lines: int = 20  # generic parser: last N output lines
    network: Literal["none", "default"] = "none"
    race: bool = False  # go test -race
    repo_contract: bool = True  # use `make verify[-changed]` when the repo has it


@dataclass(frozen=True)
class GateRun:
    outcome: GateOutcome
    report: VerifyReport
    anticheat: list[Finding]
    digest: str


def protected_at_base(proc: Proc, worktree: Path, base_sha: str) -> list[str]:
    """Globs from `.factory/protected.yaml` as of the base commit (the agent cannot loosen its own rules)."""
    r = proc.run(["git", "show", f"{base_sha}:{PROTECTED_FILE}"], cwd=worktree, timeout_s=30)
    return anticheat.load_protected(r.stdout) if r.exit_code == 0 else []


def verify_worktree(
    *,
    sandbox: Sandbox,
    git: Git,
    proc: Proc,
    worktree: Path,
    base: str,
    profile: Profile,
    vcfg: VerifyConfig,
    log_dir: Path | None,
    protected: list[str] | None = None,
    allow_config: bool | list[str] = False,
) -> GateRun:
    base_sha = git.rev_parse(worktree, base)
    globs = [*(protected or []), *protected_at_base(proc, worktree, base_sha)]
    ac = anticheat.check(git.diff(worktree, base), profile, protected=globs, allow_config=allow_config)
    report = run_verify(
        sandbox,
        worktree,
        profile,
        git.changed_files(worktree, base),
        base_sha,
        log_dir=log_dir,
        network=vcfg.network,
        race=vcfg.race,
        tail_lines=vcfg.tail_lines,
        budget_tokens=vcfg.digest_tokens,
        use_repo_contract=vcfg.repo_contract,
    )
    lines = [f"✗ anticheat [{f.sev}] {f.msg}" for f in ac]
    digest = "\n".join([*lines, report.digest()])
    outcome = GateOutcome(
        passed=report.passed and not ac,
        findings=[*ac, *report.findings()],
        summary=digest[:SUMMARY_CHARS],
        details_path=log_dir,
    )
    return GateRun(outcome, report, ac, digest)
