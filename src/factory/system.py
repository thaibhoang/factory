"""Real port implementations backed by the OS: SystemClock, SubprocessProc, GitCli, LocalSandbox."""

from __future__ import annotations

import logging
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from factory.models import ExecResult, ExecSpec
from factory.ports import Proc, Sandbox

log = logging.getLogger(__name__)


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, s: float) -> None:
        time.sleep(s)


class SubprocessProc:
    """Runs argv (never a shell string) with a timeout; output decoded as UTF-8 with replacement."""

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        stdin: str | None = None,
    ) -> ExecResult:
        full_env = {**os.environ, **env} if env else None
        start = time.monotonic()
        try:
            if stdin is not None:
                cp = subprocess.run(
                    argv,
                    cwd=cwd,
                    env=full_env,
                    input=stdin,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout_s,
                    check=False,
                )
            else:
                cp = subprocess.run(
                    argv,
                    cwd=cwd,
                    env=full_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout_s,
                    check=False,
                )
        except subprocess.TimeoutExpired as e:
            return ExecResult(
                cmd=argv,
                exit_code=124,
                stdout=_s(e.stdout),
                stderr=_s(e.stderr),
                duration_s=time.monotonic() - start,
                timed_out=True,
            )
        except FileNotFoundError as e:
            return ExecResult(cmd=argv, exit_code=127, stderr=str(e), duration_s=time.monotonic() - start)
        return ExecResult(
            cmd=argv,
            exit_code=cp.returncode,
            stdout=cp.stdout,
            stderr=cp.stderr,
            duration_s=time.monotonic() - start,
        )


def _s(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode("utf-8", "replace")


class GitError(RuntimeError):
    pass


class GitCli:
    """Thin git wrapper over the Proc port."""

    def __init__(
        self, proc: Proc, timeout_s: float = 120, *, identity: tuple[str, str] | None = None
    ) -> None:
        self.proc = proc
        self.timeout_s = timeout_s
        # `-c` args for the commits the factory makes (commit, merge); empty = the user's git config
        self.identity_args: tuple[str, ...] = (
            ("-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}") if identity else ()
        )

    def _git(self, cwd: Path, *args: str, ok_codes: tuple[int, ...] = (0,)) -> str:
        r = self.proc.run(["git", *args], cwd=cwd, timeout_s=self.timeout_s)
        if r.exit_code not in ok_codes:
            raise GitError(f"git {' '.join(args)} failed ({r.exit_code}): {r.stderr.strip()[:500]}")
        return r.stdout

    def worktree_add(self, repo: Path, path: Path, branch: str, base: str) -> None:
        self._git(repo, "worktree", "add", "-b", branch, str(path), base)

    def worktree_attach(self, repo: Path, path: Path, branch: str) -> None:
        self._git(repo, "worktree", "add", str(path), branch)

    def worktree_remove(self, repo: Path, path: Path) -> None:
        self._git(repo, "worktree", "remove", "--force", str(path))

    def _untracked(self, cwd: Path) -> list[str]:
        out = self._git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
        return [p for p in out.split("\0") if p]

    def diff(self, cwd: Path, base: str) -> str:
        parts = [self._git(cwd, "diff", "--no-color", base, "--")]
        for p in self._untracked(cwd):
            parts.append(
                self._git(cwd, "diff", "--no-color", "--no-index", "--", "/dev/null", p, ok_codes=(0, 1))
            )
        return "".join(parts)

    def changed_files(self, cwd: Path, base: str) -> list[str]:
        tracked = [p for p in self._git(cwd, "diff", "--name-only", "-z", base, "--").split("\0") if p]
        return sorted(set(tracked) | set(self._untracked(cwd)))

    def rev_parse(self, cwd: Path, ref: str) -> str:
        return self._git(cwd, "rev-parse", "--verify", ref + "^{commit}").strip()

    def commit_all(self, cwd: Path, message: str) -> str | None:
        self._git(cwd, "add", "-A")
        if not self._git(cwd, "status", "--porcelain").strip():
            return None
        self._git(cwd, *self.identity_args, "commit", "-q", "-m", message)
        return self.rev_parse(cwd, "HEAD")

    def merge_no_ff(self, cwd: Path, branch: str, message: str) -> str:
        self._git(cwd, *self.identity_args, "merge", "--no-ff", "-m", message, branch)
        return self.rev_parse(cwd, "HEAD")

    def merge_abort(self, cwd: Path) -> None:
        self._git(cwd, "merge", "--abort")

    def current_branch(self, cwd: Path) -> str:
        return self._git(cwd, "rev-parse", "--abbrev-ref", "HEAD").strip()


class StackSandbox:
    """Sandbox wrapper: specs without an `image` get the project's stack (verify profile name), so an
    isolating sandbox picks the image from config; marker-file detection stays the fallback (no stack)."""

    def __init__(self, inner: Sandbox, stack: str | None) -> None:
        self.inner = inner
        self.stack = stack

    def exec(self, spec: ExecSpec) -> ExecResult:
        if spec.image is None and self.stack:
            spec = spec.model_copy(update={"image": self.stack})
        return self.inner.exec(spec)


def with_stack(sandbox: Sandbox, stack: str | None) -> Sandbox:
    return StackSandbox(sandbox, stack) if stack and not isinstance(sandbox, LocalSandbox) else sandbox


class LocalSandbox:
    """No isolation: runs in the worktree via Proc. `network`/`image`/`mounts` are ignored."""

    def __init__(self, proc: Proc) -> None:
        self.proc = proc

    def exec(self, spec: ExecSpec) -> ExecResult:
        if (spec.argv is None) == (spec.shell is None):
            raise ValueError("ExecSpec needs exactly one of argv or shell")
        argv = list(spec.argv) if spec.argv is not None else ["bash", "-c", spec.shell or ""]
        if spec.network == "none" or spec.image or spec.mounts:
            log.debug("LocalSandbox ignores network/image/mounts for %s", argv[:3])
        return self.proc.run(argv, cwd=spec.cwd, env=spec.env or None, timeout_s=spec.timeout_s)
