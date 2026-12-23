"""Merge queue: serial `--no-ff` merge of a finished task branch into its feature worktree, verified before it
is committed.

Under the feature lock: commit the task worktree and the feature worktree (factory commits; a tree that cannot
be committed fails closed, reason `dirty`), `git merge --no-ff --no-commit`, verify, then commit the merge.
Conflict, red verify or any error → `merge --abort` only (never reset/clean: no work is lost).
Verify goes through an optional `MergeVerifier` (the verify plugin exposes a factory for one,
`factory.verify.merge_verifier(cfg, sandbox, proc)`); without it, `merge_verify` (default `make verify`)
runs in the sandbox when the worktree has a Makefile.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from factory.config import FactoryConfig
from factory.models import ExecSpec, ProjectRef, feature_of
from factory.ports import Git, Proc, Sandbox
from factory.queue.worktrees import WorktreeManager, branch_of, commit_message
from factory.system import GitError, with_stack

log = logging.getLogger(__name__)

VERIFY_TIMEOUT_S = 1800.0


class MergeVerifier(Protocol):
    def __call__(self, project: ProjectRef, worktree: Path, base: str) -> tuple[bool, str]: ...

    # (passed, short summary) for the merged worktree; `base` = feature head before the merge


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    sha: str | None = None
    reason: str = ""  # "" | "dirty" | "conflict" | "verify"; detail in `detail`
    detail: str = ""
    already: bool = False  # nothing new: the recorded, verified merge still covers the task
    task_head: str | None = None  # task branch head the verified merge contains (recorded with `sha`)


def plugin_verifier(cfg: FactoryConfig, sandbox: Sandbox, proc: Proc) -> MergeVerifier | None:
    """The verify plugin's merge verifier, if that plugin is loaded and exposes one."""
    if "factory.verify" not in cfg.plugins:
        return None
    make = getattr(importlib.import_module("factory.verify"), "merge_verifier", None)
    return make(cfg, sandbox, proc) if callable(make) else None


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

    def merge_task(
        self,
        project: ProjectRef,
        task: str,
        recorded: tuple[str, str | None] | None = None,
        fence: Callable[[], bool] | None = None,
    ) -> MergeOutcome:
        """Merge and verify `task`. `ok` means verify passed for exactly `sha`, which contains the task branch
        at `task_head` (the caller records both). `recorded` = (sha, task head) of an earlier verified merge:
        it stands only while the task head is unchanged (no new generation). `fence()` is checked before every
        write (commits, the merge, the merge commit): False → abort, reason `fenced` (the lease is gone)."""
        holds = fence or (lambda: True)
        feature = feature_of(task)
        if feature is None or feature == task:
            raise ValueError(f"not a task id: {task!r}")
        with self.worktrees.lock(project, feature):
            if not holds():
                return MergeOutcome(False, reason="fenced", detail="lease lost before the merge")
            try:
                feat_wt = self.worktrees.ensure(project, feature)
                self.worktrees.abort_interrupted(feat_wt)  # a merge cut short (crash mid-verify) restarts
                task_wt = self.worktrees.ensure(project, task)
                self.git.commit_all(task_wt, commit_message(task, "work"))
                self.git.commit_all(feat_wt, commit_message(feature, "before merging " + task))
            except GitError as e:
                return MergeOutcome(False, reason="dirty", detail=str(e)[:1000])
            tip = self.git.rev_parse(task_wt, "HEAD")
            if recorded is not None and recorded[1] == tip:
                return MergeOutcome(
                    True, sha=recorded[0], detail="already merged and verified", already=True, task_head=tip
                )
            before = self.git.rev_parse(feat_wt, "HEAD")
            if not holds():
                return MergeOutcome(False, reason="fenced", detail="lease lost before the merge")
            msg = f"Merge {task} into {feature}"
            ident: tuple[str, ...] = getattr(self.git, "identity_args", ())  # factory commit identity
            r = self.proc.run(  # merge_no_ff without the commit (the Git port always commits)
                ["git", *ident, "merge", "--no-ff", "--no-commit", "-m", msg, branch_of(task)],
                cwd=feat_wt,
                timeout_s=120,
            )
            if r.exit_code != 0:
                self._abort(feat_wt)
                return MergeOutcome(False, reason="conflict", detail=(r.stdout + r.stderr).strip()[-1000:])
            if not self.worktrees.in_merge(
                feat_wt
            ):  # merged before (crash after the merge commit): verify it
                return self._verify_head(project, feat_wt, task, tip)
            try:
                passed, summary = self._verify(project, feat_wt, before)
                if not passed:
                    self._abort(feat_wt)
                    return MergeOutcome(False, reason="verify", detail=summary[-1000:])
                if not holds():
                    self._abort(feat_wt)
                    return MergeOutcome(False, reason="fenced", detail="lease lost during verify")
                c = self.proc.run(["git", *ident, "commit", "-q", "--no-edit"], cwd=feat_wt, timeout_s=120)
                if c.exit_code != 0:
                    raise GitError(f"git commit (merge {task}): {c.stderr.strip()[:500]}")
            except BaseException:
                self._abort(feat_wt)
                raise
            sha = self.git.rev_parse(feat_wt, "HEAD")
            return MergeOutcome(True, sha=sha, detail=summary[-1000:], task_head=tip)

    def _verify_head(self, project: ProjectRef, wt: Path, task: str, tip: str) -> MergeOutcome:
        """The task is already in the feature branch but nothing recorded a verify pass: verify the commit
        that is checked out (it contains the merge). Red → the caller escalates; nothing is reverted."""
        head = self.git.rev_parse(wt, "HEAD")
        log_ = self.proc.run(["git", "log", "--merges", "--format=%H %P", "-n", "200"], cwd=wt, timeout_s=60)
        base = next(
            (ln.split()[1] for ln in log_.stdout.splitlines() if tip in ln.split()[2:]), head
        )  # first parent of the merge commit of `task`
        passed, summary = self._verify(project, wt, base)
        if not passed:
            return MergeOutcome(
                False, reason="verify", detail=("merged earlier, verify red: " + summary)[-1000:]
            )
        return MergeOutcome(
            True, sha=head, detail=("merged earlier, verified now: " + summary)[-1000:], task_head=tip
        )

    def _verify(self, project: ProjectRef, wt: Path, base: str) -> tuple[bool, str]:
        """Verify on the (clean but for the merge) tree. Afterwards the tree is put back as verify found it:
        tracked files from the index (the merge result), new untracked files removed, so a later factory
        commit picks up nothing verify wrote."""
        before = set(self.worktrees.untracked(wt))
        try:
            return self._run_verify(project, wt, base)
        finally:
            self.worktrees.restore_tracked(wt)
            self.worktrees.remove_files(wt, sorted(set(self.worktrees.untracked(wt)) - before))

    def _run_verify(self, project: ProjectRef, wt: Path, base: str) -> tuple[bool, str]:
        if self.verifier is not None:
            return self.verifier(project, wt, base)
        if not self.fallback_verify or not (wt / "Makefile").is_file():
            return True, "verify skipped (no verify plugin, no Makefile)"
        spec = ExecSpec(argv=tuple(self.fallback_verify), cwd=wt, timeout_s=VERIFY_TIMEOUT_S)
        r = with_stack(self.sandbox, project.stack).exec(spec)
        tail = (r.stdout + r.stderr).strip().splitlines()[-30:]
        return r.exit_code == 0 and not r.timed_out, "\n".join(tail)

    def _abort(self, wt: Path) -> None:
        if self.worktrees.in_merge(wt):
            self.git.merge_abort(wt)
