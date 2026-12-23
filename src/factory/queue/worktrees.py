"""Worktree manager: one worktree per feature (`<root>/<project>/FEAT-x` on `ctx/FEAT-x`, from the project's
base branch) and one per task (`<root>/<project>/T-x` on `ctx/T-x`, from the feature branch)."""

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
        """The subject's worktree, created on first use (a task's feature worktree first)."""
        path = self.path(project, subject)
        if (path / ".git").exists():
            return path
        if TASK_RE.match(subject):
            feature = feature_of(subject)
            assert feature is not None
            self.ensure(project, feature)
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
        if exists:  # branch survived a removed worktree: attach it again (the Git port only creates branches)
            r = self.proc.run(
                ["git", "worktree", "add", str(path), branch], cwd=project.repo_path, timeout_s=120
            )
            if r.exit_code != 0:
                raise GitError(f"git worktree add {path} {branch}: {r.stderr.strip()[:500]}")
        else:
            self.git.worktree_add(project.repo_path, path, branch, base)
        log.info("worktree %s on %s", path, branch)
        return path

    def remove(self, project: ProjectRef, subject: str) -> None:
        path = self.path(project, subject)
        if path.exists():
            self.git.worktree_remove(project.repo_path, path)

    @contextmanager
    def lock(self, project: ProjectRef, feature: str) -> Iterator[None]:
        """Exclusive use of a feature worktree (stages on the feature, merges into it). Works across
        threads and processes (flock on a separate open file)."""
        path = self.path(project, feature).with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
