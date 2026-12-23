from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from factory.models import Finding
from factory.system import GitCli, SubprocessProc
from factory.verify import anticheat, changeset
from factory.verify.profile import Profile


class Repo:
    """A tmp git repo: files committed on `main` as the base, then edited in the working tree."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.git = GitCli(SubprocessProc())
        self.store = changeset.ObjectStore(root.parent / "store")
        self.pinned: changeset.Manifest | None = None
        self.sh("git", "init", "-q", "-b", "main")

    def sh(self, *argv: str) -> str:
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@x",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@x",
            "PATH": "/usr/bin:/bin:/usr/local/bin",
        }
        return subprocess.run(argv, cwd=self.root, check=True, capture_output=True, text=True, env=env).stdout

    def write(self, path: str, text: str) -> Repo:
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return self

    def rm(self, path: str) -> Repo:
        (self.root / path).unlink()
        return self

    def commit(self, msg: str = "base") -> Repo:
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", msg)
        return self

    def sha(self, ref: str = "main") -> str:
        return self.sh("git", "rev-parse", ref).strip()

    def pin(self) -> changeset.Manifest:
        """Pin the worktree as it is now (what the plan_run hook does before the agent runs)."""
        self.pinned = changeset.pin_worktree(SubprocessProc(), self.root, self.sha(), self.store)
        return self.pinned

    def manifest(self) -> changeset.Manifest:
        """The explicit pin if any, else the `main` commit (what the CLI does)."""
        return self.pinned or changeset.pin_commit(SubprocessProc(), self.root, self.sha(), self.store)

    def cs(self) -> changeset.ChangeSet:
        return changeset.compute(self.root, self.manifest(), self.store)

    def ac(self, profile: Profile, **kw: Any) -> list[Finding]:
        return anticheat.check(self.cs(), profile, **kw)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    root = tmp_path / "wt"
    root.mkdir()
    return Repo(root)


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Any]:
    """Pipeline setup of test_plugin (go repo, scripted sandbox, verify plugin) for other test modules."""
    from tests.verify.test_plugin import make_setup

    yield from make_setup(tmp_path)
