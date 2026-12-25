"""Anti-cheat + verify of one worktree against a pinned manifest → `GateOutcome` (hook and CLI)."""

from __future__ import annotations

import difflib
import shutil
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
    # payload `protected` files (acceptance tests QA writes for the task) are protected for these roles;
    # the repo's `.factory/protected.yaml` globs are protected for every role
    protect_roles: list[str] = ["dev"]
    digest_tokens: int = 1200  # failure digest budget (all steps)
    tail_lines: int = 20  # generic parser: last N output lines
    network: Literal["none", "default"] = "none"
    race: bool = False  # go test -race
    repo_contract: bool = True  # use `make verify[-changed]` when the repo has it
    install_hooks: bool = True  # install the Claude Code guard hooks into the worktree before each run


@dataclass(frozen=True)
class GateRun:
    outcome: GateOutcome
    report: VerifyReport
    anticheat: list[Finding]
    digest: str
    protected: list[str]
    head: Manifest  # the worktree as checked
    proven: bool | None = None  # protected tests proven in a scoring copy; None = evidence unproven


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


def drop_generated(worktree: Path, base: Manifest, profile: Profile, deps_root: Path | None) -> Manifest:
    """Delete `generated` dirs and the worktree's own `deps.link`; returns `base` without them. An agent that
    ran `npm ci` or a build would otherwise have "changed" thousands of files. A dir with files that were not
    git-ignored at the pin is part of the project and stays."""
    dirs = list(profile.generated)
    if deps_root is not None and profile.deps is not None and profile.deps.link:
        dirs.append(profile.deps.link)
    gone: list[str] = []
    for d in dirs:
        inside = (d, f"{d}/")
        if any(changeset.under(p, inside) and not changeset.under(p, base.ignored) for p in base.files):
            continue
        path = worktree / d
        if not path.parent.resolve().is_relative_to(worktree.resolve()):
            continue  # a parent is a symlink out of the worktree: never delete there
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        gone += inside
    files = {p: e for p, e in base.files.items() if not changeset.under(p, gone)}
    return Manifest(files, base.ignored, base.base_sha)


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
    env: dict[str, str] | None = None,
    deps_root: Path | None = None,
    cache_root: Path | None = None,
    pristine: dict[str, str] | None = None,
    own: list[str] | None = None,
) -> GateRun:
    """`protected`: globs protected for this role (the repo's `.factory/protected.yaml` at the pin is always
    added). `pristine` {path: sha256}: authoritative copies of protected files (plugin); without it protected
    files are compared with `base` (CLI). `own`: globs of protected files this role writes itself (QA's
    acceptance tests): their current version takes part in the proof run."""
    globs = [*(protected or []), *protected_in(base, store)]
    base = drop_generated(worktree, base, profile, deps_root)
    cs = changeset.compute(worktree, base, store, dangerous=dangerous(profile), always_text=textual(profile))
    ac = anticheat.check(cs, profile, protected=globs, allow_config=allow_config, pristine=pristine)
    proof = _proof_files(cs, store, profile, globs, pristine, own or [])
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
        proof_files=proof,
        proof_support=_support(cs, store, profile, proof, _flagged(ac)),
    )
    lines = [f"✗ anticheat [{f.sev}] {f.msg}" for f in ac]
    ran_tests = not collect_only and any(
        s.name in {st.name for st in profile.steps if st.kind == "test"} and s.status != "skip"
        for s in report.steps
    )
    evidence = []
    if report.proven is None and ran_tests:  # gate_code must know the pass is the runner's word only
        evidence = [
            "evidence: unproven (no protected acceptance tests; the pass is the test runner's own report:"
            " review test and test-setup changes in the diff)"
        ]
    elif report.proven:
        evidence = ["evidence: proven (protected tests passed in a scoring copy, canary failed)"]
    flagged = {f.at.rsplit(":", 1)[0] for f in ac if f.at and f.ref == "anticheat:tamper-conftest"}
    conftests = [c.path for c in cs.changes if match_any(c.path, ["conftest.py"]) and c.path not in flagged]
    if conftests:  # allowed, but gate_code should know the test setup changed
        lines.append(f"note: conftest.py changed ({', '.join(conftests[:5])}); not loaded by protected tests")
    body = "\n".join([*lines, report.digest()])
    digest = "\n".join([body, *evidence])
    outcome = GateOutcome(
        passed=report.passed and not ac,
        findings=[*ac, *report.findings()],
        summary="\n".join([*evidence, body])[:SUMMARY_CHARS],  # evidence first: never cut off
        details_path=log_dir,
    )
    return GateRun(outcome, report, ac, digest, globs, cs.head_manifest(), report.proven)


def _flagged(ac: list[Finding]) -> set[str]:
    return {f.at.rsplit(":", 1)[0] for f in ac if f.at and f.ref.startswith("anticheat:tamper")}


def _support(
    cs: ChangeSet, store: ObjectStore, profile: Profile, proof: dict[str, bytes], flagged: set[str]
) -> dict[str, bytes | None]:
    """Pinned bytes of the proof's support files (None: not at the pin → removed from the copy). Files a
    tamper rule flagged are removed from the copy too (the finding stays)."""
    out: dict[str, bytes | None] = {p: None for p in flagged if p not in proof}
    for p in sorted(cs.base.files.keys() | cs.head.keys()):
        if p in proof or not match_any(p, profile.proof_support):
            continue
        e = cs.base.files.get(p)
        out[p] = store.get(e.digest) if e is not None and e.mode == "file" else None
    return out


def _proof_files(
    cs: ChangeSet,
    store: ObjectStore,
    profile: Profile,
    globs: list[str],
    pristine: dict[str, str] | None,
    own: list[str],
) -> dict[str, bytes]:
    """Protected test files for the proof run: pristine copies (or the pin's copies without `pristine`),
    plus the role's own protected test files as they are now."""
    if pristine is not None:
        src = dict(pristine)
    else:
        src = {p: e.digest for p, e in cs.base.files.items() if match_any(p, globs) and e.mode == "file"}
    src |= {p: e.digest for p, e in cs.head.items() if own and match_any(p, own) and e.mode == "file"}
    out = {}
    for p, d in src.items():
        if profile.is_test(p) and (data := store.get(d)) is not None:
            out[p] = data
    return out
