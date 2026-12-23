from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.system import GitCli, SubprocessProc


class Repo:
    """A tmp git repo: files committed on `main` as the base, then edited in the working tree."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.git = GitCli(SubprocessProc())
        self.sh("git", "init", "-q", "-b", "main")

    def sh(self, *argv: str) -> str:
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin:/usr/local/bin"}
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

    def diff(self) -> str:
        return self.git.diff(self.root, "main")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    root = tmp_path / "wt"
    root.mkdir()
    return Repo(root)
