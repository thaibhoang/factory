"""Run a profile's steps through the Sandbox port and build a `VerifyReport` with a trimmed digest."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from factory.models import ExecResult, ExecSpec, Finding
from factory.ports import Sandbox
from factory.verify.digest import Problem, parse
from factory.verify.profile import Profile, Step, related_tests, render, repo_contract
from factory.verify.proof import run_proof

log = logging.getLogger(__name__)

StepStatus = Literal["pass", "fail", "skip"]
FINDING_CHARS = 300  # Finding.msg is cut to 300 chars by the orchestrator
WHEN_TIMEOUT_S = 30
SAME_AS_EARLIER = "same failure as an earlier step"


@dataclass(frozen=True)
class StepResult:
    name: str
    status: StepStatus
    required: bool = True
    duration_s: float = 0.0
    exit_code: int | None = None
    note: str = ""
    problems: tuple[Problem, ...] = ()
    when_skipped: bool = False  # its `when` condition failed (e.g. tool missing): reported as a warning

    @property
    def blocking(self) -> bool:
        return self.status == "fail" and self.required


@dataclass(frozen=True)
class VerifyReport:
    steps: tuple[StepResult, ...]
    log_dir: Path | None = None
    budget_tokens: int = 1200
    proven: bool | None = None  # proof run result; None = no proof possible (evidence unproven)

    @property
    def passed(self) -> bool:
        return not any(s.blocking for s in self.steps)

    def stats(self) -> list[dict[str, object]]:
        return [
            {"name": s.name, "status": s.status, "duration_s": round(s.duration_s, 3), "exit": s.exit_code}
            | ({"note": s.note} if s.note else {})
            for s in self.steps
        ]

    def kept(self) -> dict[str, tuple[list[Problem], int]]:
        """Per failed step: the problems that fit the budget (split evenly) and how many were dropped."""
        kept: dict[str, tuple[list[Problem], int]] = {}
        failed = [s for s in self.steps if s.status == "fail"]
        share = max(200, self.budget_tokens * 4 // max(1, len(failed)))  # chars
        for s in failed:
            used, keep = 0, list[Problem]()
            for p in s.problems:
                ln = p.line()
                if keep and used + len(ln) > share:
                    break
                if not keep:  # the first problem always shows, cut to the share (a long generic tail)
                    p = Problem(p.at, p.msg[: max(80, share - len(p.at or "") - 2)])
                keep.append(p)
                used += len(ln)
            kept[s.name] = (keep, len(s.problems) - len(keep))
        return kept

    def digest(self) -> str:
        """Failures only, within the token budget (≈ chars/4)."""
        ran = [s for s in self.steps if s.status != "skip"]
        warn = [f"! {s.name} skipped: {s.note}" for s in self.steps if s.status == "skip" and s.when_skipped]
        failed = [s for s in self.steps if s.status == "fail"]
        if not failed:
            return "\n".join([f"verify passed ({len(ran)} run, {len(self.steps) - len(ran)} skipped)", *warn])
        head = "verify FAILED" if not self.passed else "verify passed with warnings"
        logs = f" — logs: {self.log_dir}" if self.log_dir else ""
        lines = [f"{head}: {len(failed)}/{len(ran)} steps failed{logs}"]
        kept = self.kept()
        for s in failed:
            keep, more = kept[s.name]
            label = "" if s.required else " (not required)"
            lines.append(f"✗ {s.name}{label} (exit {s.exit_code}{', ' + s.note if s.note else ''})")
            lines += ["  " + ln for p in keep for ln in p.line().splitlines()]
            if more:
                lines.append(f"  … {more} more")
        return "\n".join(lines + warn)

    def findings(self) -> list[Finding]:
        out: list[Finding] = []
        kept = self.kept()
        for s in self.steps:
            if not s.blocking:
                continue
            keep, more = kept[s.name]
            ids: set[str] = set()
            for k, p in enumerate(keep, 1):
                fid = finding_id(s.name, p)
                if fid in ids:
                    continue
                ids.add(fid)
                msg = p.line() + (f" (+{more} more in step {s.name})" if more and k == len(keep) else "")
                out.append(
                    Finding(
                        id=fid,
                        sev="blocker",
                        ref=f"verify:{s.name}",
                        at=p.at,
                        msg=_flat(msg)[:FINDING_CHARS],
                        source="verify",
                    )
                )
        return out


def finding_id(step: str, p: Problem) -> str:
    """Follows the content, not the position: file (no line) + message without digits. A different error in
    the next round is a new finding; the same one keeps its id (and its rounds)."""
    path = (p.at or "").split(":", 1)[0]
    key = f"{path}|{re.sub(r'[0-9]+', '', p.msg)}"
    return f"V-{_slug(step)}-{hashlib.sha1(key.encode()).hexdigest()[:8]}"


def _flat(s: str) -> str:
    return " | ".join(ln.strip() for ln in s.splitlines() if ln.strip())


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s)


def run_verify(
    sandbox: Sandbox,
    worktree: Path,
    profile: Profile,
    changed: list[str],
    base_sha: str,
    *,
    log_dir: Path | None = None,
    network: Literal["none", "default"] = "none",
    race: bool = False,
    env: dict[str, str] | None = None,
    tail_lines: int = 20,
    budget_tokens: int = 1200,
    use_repo_contract: bool = True,
    collect_only: bool = False,
    deps_root: Path | None = None,
    cache_root: Path | None = None,
    patch: Path | None = None,
    proof_files: dict[str, bytes] | None = None,
    proof_support: dict[str, bytes | None] | None = None,
) -> VerifyReport:
    """Run the repo contract (`make verify[-changed]`) if present, else the profile's steps. Every step runs
    (one round shows all failures); problems already reported by an earlier step are dropped.
    `collect_only` (qa): test steps only compile/collect the tests (their `collect` command); the repo
    contract is not used since it runs the tests.
    `deps_root`/`cache_root`: factory-owned dirs for rebuilt dependencies and tool caches (profile `deps`,
    `env`); without them the checks run with whatever the environment provides (unit tests).
    `proof_files` {path: pristine bytes}: protected test files; the tests are proven in a scoring copy
    (`proof.run_proof`). Without them the report is `proven=None` (evidence unproven)."""
    contract = repo_contract(worktree) if use_repo_contract and not collect_only else None
    steps: tuple[Step, ...] = (contract,) if contract else profile.steps
    if log_dir:
        log_dir.mkdir(parents=True, exist_ok=True)
    results: list[StepResult] = []
    run_env = dict(env or {})
    mounts: tuple[str, ...] = ()
    if cache_root is not None:
        cache_root.mkdir(parents=True, exist_ok=True)
        run_env |= {k: v.replace("{cache}", str(cache_root)) for k, v in profile.env.items()}
        run_env["VERIFY_CACHE"] = str(cache_root)
        mounts += (f"{cache_root}:{cache_root}",)
    else:
        run_env |= {k: v for k, v in profile.env.items() if "{cache}" not in v}
    if deps_root is not None and cache_root is not None:
        deps_env, failed, note = prepare_deps(
            sandbox, worktree, profile, deps_root, run_env, mounts, tail_lines
        )
        if failed is not None:
            return VerifyReport((failed,), log_dir, budget_tokens)
        if note:
            results.append(StepResult("deps", "pass", note=note))
        run_env |= deps_env
        if "VERIFY_DEPS" in deps_env:  # read-only for the checks: code under test must not write the copy
            mounts += (f"{deps_env['VERIFY_DEPS']}:{deps_env['VERIFY_DEPS']}:ro",)
    try:
        return _run_steps(
            sandbox,
            worktree,
            profile,
            steps,
            contract is not None,
            changed,
            base_sha,
            results,
            run_env,
            mounts,
            network,
            race,
            log_dir,
            tail_lines,
            budget_tokens,
            collect_only,
            patch,
            proof_files,
            proof_support,
        )
    finally:
        _unlink_deps(worktree, profile, deps_root)


def _unlink_deps(worktree: Path, profile: Profile, deps_root: Path | None) -> None:
    """The factory's dependency copy is linked into the worktree only while the checks run."""
    if profile.deps is None or not profile.deps.link or deps_root is None:
        return
    link = worktree / profile.deps.link
    if link.is_symlink() and Path(os.readlink(link)).is_relative_to(deps_root):
        link.unlink()


def _run_steps(
    sandbox: Sandbox,
    worktree: Path,
    profile: Profile,
    steps: tuple[Step, ...],
    contract: bool,
    changed: list[str],
    base_sha: str,
    results: list[StepResult],
    run_env: dict[str, str],
    mounts: tuple[str, ...],
    network: Literal["none", "default"],
    race: bool,
    log_dir: Path | None,
    tail_lines: int,
    budget_tokens: int,
    collect_only: bool,
    patch: Path | None,
    proof_files: dict[str, bytes] | None,
    proof_support: dict[str, bytes | None] | None,
) -> VerifyReport:
    seen: set[str] = set()
    first = len(results)  # results before the steps (a `deps` rebuild note)

    def spec(cmd: str, timeout_s: float) -> ExecSpec:
        return ExecSpec(
            shell=cmd, cwd=worktree, env=run_env, timeout_s=timeout_s, network=network, mounts=mounts
        )

    for i, step in enumerate(steps, 1):
        if step.when:
            w = sandbox.exec(spec(step.when, WHEN_TIMEOUT_S))
            if w.exit_code != 0:
                log.warning("verify step %s skipped: `%s` failed", step.name, step.when)
                note = f"`{step.when[:60]}` failed"
                results.append(StepResult(step.name, "skip", step.required, note=note, when_skipped=True))
                continue
        cmd = render(step, worktree, profile, changed, base_sha, race, collect=collect_only, patch=patch)
        if cmd is None:
            results.append(StepResult(step.name, "skip", step.required, note="nothing changed for this step"))
            continue
        r = sandbox.exec(spec(cmd, step.timeout_s))
        if log_dir:
            _write_log(log_dir / f"{i:02d}-{_slug(step.name)}.log", cmd, r)
        need_evidence = step.kind == "test" and not collect_only and step.evidence is not None
        results.append(_judge(step, r, worktree, seen, tail_lines, need_evidence))
    if not contract:
        results += _no_runner(steps, results[first:], worktree, profile, changed)
    proven: bool | None = None
    if proof_files and not collect_only and not any(r.blocking for r in results):  # else nothing to prove
        run_dir = log_dir or Path(tempfile.mkdtemp(prefix="verify-proof-"))
        pr = run_proof(
            sandbox, worktree, profile.name, proof_files, run_dir, run_env, mounts, support=proof_support
        )
        if pr is not None:
            proven = pr.ok
            note = f"{pr.expected} protected tests + canary"
            results.append(StepResult("proof", "pass" if pr.ok else "fail", note=note, problems=pr.problems))
    return VerifyReport(tuple(results), log_dir, budget_tokens, proven)


def _no_runner(
    steps: tuple[Step, ...], results: list[StepResult], worktree: Path, profile: Profile, changed: list[str]
) -> list[StepResult]:
    """Related tests exist but every test step was skipped by its `when` (runner missing or removed): fail."""
    tests = [r for s, r in zip(steps, results, strict=True) if s.kind == "test"]
    if not tests or not all(r.when_skipped for r in tests):
        return []
    related = related_tests(worktree, profile, changed)
    if not related:
        return []
    msg = f"no test runner available for {len(related)} related test file(s) (e.g. {related[0]})"
    return [StepResult("test-runner", "fail", True, exit_code=None, problems=(Problem(None, msg),))]


def _evidence(pattern: str, out: str) -> bool:
    """The test runner reported at least one passed test (a capture group, if any, is a count > 0)."""
    return any(not m.groups() or int(m.group(1) or 0) > 0 for m in re.finditer(pattern, out, re.M))


def _judge(
    step: Step, r: ExecResult, worktree: Path, seen: set[str], tail_lines: int, need_evidence: bool = False
) -> StepResult:
    if not r.timed_out and r.exit_code in step.ok_codes:
        if need_evidence and step.evidence and not _evidence(step.evidence, r.stdout + "\n" + r.stderr):
            msg = "exit 0 but no test reported as passed (did the run end early, e.g. os._exit / TestMain?)"
            return StepResult(
                step.name, "fail", step.required, r.duration_s, r.exit_code, problems=(Problem(None, msg),)
            )
        return StepResult(step.name, "pass", step.required, r.duration_s, r.exit_code)
    out = (r.stdout + "\n" + r.stderr).replace(f"{worktree.resolve()}/", "").replace(f"{worktree}/", "")
    probs = _go_relative(parse(step.parser, out, tail_lines=tail_lines), worktree)
    fresh = [p for p in probs if p.line() not in seen] or [Problem(probs[0].at, SAME_AS_EARLIER)]
    seen.update(p.line() for p in probs)
    note = f"timed out after {step.timeout_s:g}s" if r.timed_out else ""
    return StepResult(step.name, "fail", step.required, r.duration_s, r.exit_code, note, tuple(fresh))


def prepare_deps(
    sandbox: Sandbox,
    worktree: Path,
    profile: Profile,
    deps_root: Path,
    env: dict[str, str],
    mounts: tuple[str, ...],
    tail_lines: int = 20,
) -> tuple[dict[str, str], StepResult | None, str]:
    """Rebuild the profile's dependencies from its lockfiles into `deps_root/<hash of the lockfiles>` (once
    per hash, network allowed) and link them into the worktree. The worktree's own copies are never used.
    A copy whose stat stamp changed since install (poisoned) is rebuilt. Returns the env for the checks, a
    failed `deps` step or None, and a note when the copy was rebuilt."""
    spec = profile.deps
    if spec is None:
        return {}, None, ""
    link = worktree / spec.link if spec.link else None
    locks = [lf for lf in spec.lockfiles if (worktree / lf).is_file()]
    if not locks:
        if link is not None:
            _remove(link)  # never run the worktree's own copy
        need = [r for r in spec.requires if (worktree / r).is_file()]
        if need:
            names = " or ".join(spec.lockfiles)
            msg = f"{need[0]} without {names}: dependencies cannot be rebuilt (commit a lockfile)"
            return {}, StepResult("deps", "fail", exit_code=None, problems=(Problem(need[0], msg),)), ""
        return {}, None, ""
    # one copy per kind of sandbox: a venv built on the host points at an interpreter no container has
    h = hashlib.sha256(f"{profile.name}\0{type(sandbox).__name__}".encode())
    for lf in locks:
        h.update(lf.encode() + b"\0" + (worktree / lf).read_bytes() + b"\0")
    target = deps_root / h.hexdigest()[:24]
    stamp_file = deps_root / f"{target.name}.stamp"
    note = ""
    if target.exists() and (not stamp_file.is_file() or stamp_file.read_text() != _stamp(target)):
        note = "rebuilt: the dependency copy changed since it was installed"
        log.warning("verify deps %s changed since install: rebuilding", target)
        shutil.rmtree(target, ignore_errors=True)
    if not target.exists():
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        r = sandbox.exec(
            ExecSpec(
                shell=spec.install,
                cwd=worktree,
                env={**env, "VERIFY_DEPS": str(target)},
                timeout_s=spec.timeout_s,
                network="default",
                mounts=(*mounts, f"{target}:{target}"),
            )
        )
        if r.timed_out or r.exit_code != 0:
            shutil.rmtree(target, ignore_errors=True)
            probs = parse("generic", r.stdout + "\n" + r.stderr, tail_lines=tail_lines)
            return (
                {},
                StepResult(
                    "deps", "fail", True, r.duration_s, r.exit_code, "rebuild from lockfile", tuple(probs)
                ),
                note,
            )
        stamp_file.write_text(_stamp(target))
    if link is not None and spec.link:
        _remove(link)
        if (target / spec.link).is_dir():  # a profile may cover a part of the repo that is not there
            link.symlink_to(target / spec.link)
    env_out = {
        "VERIFY_DEPS": str(target),
        **{k: v.replace("{deps}", str(target)) for k, v in spec.env.items()},
    }
    return env_out, None, note


def _stamp(d: Path) -> str:
    """Hash of every entry's (path, mode, size, mtime, ctime): a write since install changes ctime, which an
    unprivileged process cannot set back."""
    h = hashlib.sha256()
    for root, dirs, files in os.walk(d):
        dirs.sort()
        for name in sorted([*dirs, *files]):
            p = os.path.join(root, name)
            st = os.lstat(p)
            rel = os.path.relpath(p, d)
            h.update(f"{rel}\0{st.st_mode}\0{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\n".encode())
    return h.hexdigest()


def _remove(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def _go_relative(probs: list[Problem], worktree: Path) -> list[Problem]:
    """`example.com/m/pkg/x_test.go:7` → `pkg/x_test.go:7` using the module path of go.mod."""
    mod = worktree / "go.mod"
    text = mod.read_text(encoding="utf-8", errors="replace") if mod.is_file() else ""
    m = re.search(r"^module\s+(\S+)", text, re.M)
    if not m:
        return probs
    prefix = m.group(1) + "/"
    return [Problem(p.at[len(prefix) :], p.msg) if p.at and p.at.startswith(prefix) else p for p in probs]


def _write_log(path: Path, cmd: str, r: ExecResult) -> None:
    path.write_text(
        f"$ {cmd}\n# exit {r.exit_code}{' (timed out)' if r.timed_out else ''} in {r.duration_s:.2f}s\n"
        f"## stdout\n{r.stdout}\n## stderr\n{r.stderr}\n",
        encoding="utf-8",
    )
