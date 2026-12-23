"""Merge queue: serial `--no-ff` merge of a finished task branch into its feature worktree, then verify.

Conflict or red verify → the feature branch is reset to where it was (merge aborted), `merge.failed`.
Verify goes through an optional `MergeVerifier` (the verify plugin may expose one as
`factory.verify.verify_worktree`); without it, `merge_verify` (default `make verify`) runs in the sandbox
when the worktree has a Makefile.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from factory.models import ExecSpec, ProjectRef, feature_of
from factory.ports import Git, Proc, Sandbox
from factory.queue.worktrees import WorktreeManager, branch_of
from factory.system import GitError

log = logging.getLogger(__name__)

VERIFY_TIMEOUT_S = 1800.0


class MergeVerifier(Protocol):
    def __call__(self, project: ProjectRef, worktree: Path, base: str) -> tuple[bool, str]: ...

    # (passed, short summary) for the merged worktree; `base` = feature head before the merge


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    sha: str | None = None
    reason: str = ""  # "conflict" | "verify" | "" ; detail in `detail`
    detail: str = ""


def plugin_verifier(plugins: list[str]) -> MergeVerifier | None:
    """The verify plugin's worktree verifier, if that plugin is loaded and exposes one."""
    if "factory.verify" not in plugins:
        return None
    fn = getattr(importlib.import_module("factory.verify"), "verify_worktree", None)
    return fn if callable(fn) else None


class MergeQueue:
    def __init__(
        self,
        git: Git,
        proc: Proc,
        sandbox: Sandbox,
        worktrees: WorktreeManager,
        *,
        verifier: MergeVerifier | None = None,
        fallback_verify: list[str] | None = None,
    ) -> None:
        self.git = git
        self.proc = proc
        self.sandbox = sandbox
        self.worktrees = worktrees
        self.verifier = verifier
        self.fallback_verify = fallback_verify if fallback_verify is not None else ["make", "verify"]

    def merge_task(self, project: ProjectRef, task: str) -> MergeOutcome:
        """Commit the task worktree, merge its branch into the feature worktree, verify."""
        feature = feature_of(task)
        if feature is None or feature == task:
            raise ValueError(f"not a task id: {task!r}")
        task_wt = self.worktrees.ensure(project, task)
        self.git.commit_all(task_wt, f"{task}: work (factory)")
        with self.worktrees.lock(project, feature):
            feat_wt = self.worktrees.ensure(project, feature)
            before = self.git.rev_parse(feat_wt, "HEAD")
            try:
                sha = self.git.merge_no_ff(feat_wt, branch_of(task), f"Merge {task} into {feature}")
            except GitError as e:
                self._reset(feat_wt, before)
                return MergeOutcome(False, reason="conflict", detail=str(e)[:1000])
            passed, summary = self._verify(project, feat_wt, before)
            if not passed:
                self._reset(feat_wt, before)
                return MergeOutcome(False, reason="verify", detail=summary[:1000])
            return MergeOutcome(True, sha=sha, detail=summary[:1000])

    def _verify(self, project: ProjectRef, wt: Path, base: str) -> tuple[bool, str]:
        if self.verifier is not None:
            return self.verifier(project, wt, base)
        if not self.fallback_verify or not (wt / "Makefile").is_file():
            return True, "verify skipped (no verify plugin, no Makefile)"
        r = self.sandbox.exec(ExecSpec(argv=tuple(self.fallback_verify), cwd=wt, timeout_s=VERIFY_TIMEOUT_S))
        tail = (r.stdout + r.stderr).strip().splitlines()[-30:]
        return r.exit_code == 0 and not r.timed_out, "\n".join(tail)

    def _reset(self, wt: Path, sha: str) -> None:
        """Abort an unfinished merge and drop a finished one: the feature branch is back at `sha`."""
        self.proc.run(["git", "merge", "--abort"], cwd=wt, timeout_s=60)
        r = self.proc.run(["git", "reset", "--hard", sha], cwd=wt, timeout_s=60)
        if r.exit_code != 0:
            raise GitError(f"git reset --hard {sha} in {wt}: {r.stderr.strip()[:500]}")
