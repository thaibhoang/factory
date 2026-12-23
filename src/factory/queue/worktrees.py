"""Worktree manager: one worktree per feature (`<root>/<project>/FEAT-x` on `ctx/FEAT-x`, from the project's
base branch) and one per task (`<root>/<project>/T-x` on `ctx/T-x`, forked from a factory commit of the
feature worktree, so a task sees the spec/plan written there)."""

from __future__ import annotations

import fcntl
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from factory.models import FEATURE_RE, TASK_RE, ProjectRef, feature_of
from factory.ports import Git, Proc
from factory.system import GitError

log = logging.getLogger(__name__)


def branch_of(subject: str) -> str:
    return f"ctx/{subject}"


def commit_message(subject: str, what: str) -> str:
    return f"{subject}: {what} (factory)"


class WorktreeManager:
    def __init__(self, git: Git, proc: Proc, root: Path) -> None:
        self.git = git
        self.proc = proc
        self.root = root

    def path(self, project: ProjectRef, subject: str) -> Path:
        if not (FEATURE_RE.match(subject) or TASK_RE.match(subject)):
            raise ValueError(f"not a feature/task id: {subject!r}")  # also keeps paths inside root
        return self.root / project.name / subject

    def ensure(self, project: ProjectRef, subject: str) -> Path:
        """The subject's worktree, created on first use. For a task, call under the feature's `lock`: the
        feature worktree is committed first and the task forks from that commit."""
        path = self.path(project, subject)
        if (path / ".git").exists():
            return path
        if TASK_RE.match(subject):
            feature = feature_of(subject)
            assert feature is not None
            feat = self.ensure(project, feature)
            self.git.commit_all(feat, commit_message(feature, "before forking " + subject))
            base = branch_of(feature)
        else:
            base = project.base_branch
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = branch_of(subject)
        try:
            self.git.rev_parse(project.repo_path, branch)
            exists = True
        except GitError:
            exists = False
        if exists:  # branch survived a removed worktree: attach it again
            self._git(project.repo_path, "worktree", "prune")
            self._attach(project.repo_path, path, branch)
        else:
            self.git.worktree_add(project.repo_path, path, branch, base)
        log.info("worktree %s on %s", path, branch)
        return path

    def fork_point(self, project: ProjectRef, task: str) -> str:
        """Commit the task branch was forked from (a task branch never merges its feature back in)."""
        feature = feature_of(task)
        assert feature is not None and feature != task
        return self._git(self.path(project, task), "merge-base", "HEAD", branch_of(feature)).strip()

    def remove(self, project: ProjectRef, subject: str) -> None:
        path = self.path(project, subject)
        if path.exists():
            self.git.worktree_remove(project.repo_path, path)

    @contextmanager
    def lock(self, project: ProjectRef, feature: str) -> Iterator[None]:
        """Exclusive use of a feature worktree (feature stages, task forks, merges). Works across threads
        and processes (flock on a separate open file). Not reentrant."""
        path = self.path(project, feature).with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def in_merge(self, wt: Path) -> bool:
        r = self.proc.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=wt, timeout_s=60)
        return r.exit_code == 0

    # TODO(core-2): Git.worktree_attach / Git.merge_abort land with core-2; drop the proc fallbacks then.
    def _attach(self, repo: Path, path: Path, branch: str) -> None:
        attach = getattr(self.git, "worktree_attach", None)
        if attach is not None:
            attach(repo, path, branch)
        else:
            self._git(repo, "worktree", "add", str(path), branch)

    def merge_abort(self, wt: Path) -> None:
        abort = getattr(self.git, "merge_abort", None)
        if abort is not None:
            abort(wt)
        else:
            self._git(wt, "merge", "--abort")

    def _git(self, cwd: Path, *args: str) -> str:
        r = self.proc.run(["git", *args], cwd=cwd, timeout_s=120)
        if r.exit_code != 0:
            raise GitError(f"git {' '.join(args)} failed ({r.exit_code}): {r.stderr.strip()[:500]}")
        return r.stdout
