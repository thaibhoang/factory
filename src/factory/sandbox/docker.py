"""`DockerSandbox` (provider `docker`): one `docker run --rm` per command, isolated and reproducible.

The worktree is bind-mounted at /work; image per stack (`docker/<stack>/Dockerfile`); named cache volumes;
no network unless the spec asks; CPU/memory/pids limits; read-only root fs with a tmpfs /tmp; the worktree
owner's uid:gid; only allowlisted, non-secret env. Commands are argv lists (a `shell` spec runs as
`sh -c <string>` inside the container, never through a host shell). Timeout → `docker kill`.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from factory.ids import new_id
from factory.models import ExecResult, ExecSpec
from factory.ports import Proc

log = logging.getLogger(__name__)

SECRET_RE = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)
_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
STACK_MARKERS: tuple[tuple[str, str], ...] = (
    ("go.mod", "go"),
    ("Gemfile", "ruby"),
    ("package.json", "node"),
    ("pyproject.toml", "python"),
    ("requirements.txt", "python"),
    ("setup.py", "python"),
)
DEFAULT_CACHES: dict[str, dict[str, str]] = {
    "go": {"factory-gomod": "/cache/gomod", "factory-gocache": "/cache/gocache"},
    "python": {"factory-pip": "/cache/pip"},
    "ruby": {"factory-bundle": "/cache/bundle"},
    "node": {"factory-npm": "/cache/npm"},
}
DEFAULT_ENV_ALLOW = ["LANG", "LC_*", "TZ", "CI", "BASE", "GO*", "CGO_ENABLED", "PYTHON*", "PIP_*", "PYTEST_*",
                     "NODE_ENV", "NPM_CONFIG_*", "BUNDLE_*", "RAILS_ENV", "RACK_ENV"]  # fmt: skip


class SandboxConfig(BaseModel):
    """Config section `sandbox:` (`kind: docker` selects this sandbox; core's default is `local`)."""

    model_config = ConfigDict(extra="forbid")

    kind: str = "local"
    binary: str = "docker"
    image_prefix: str = "factory-"  # image of stack S = images[S] or f"{image_prefix}{S}:latest"
    images: dict[str, str] = Field(default_factory=dict)
    default_stack: str | None = None  # when neither the spec nor marker files name one
    cpus: float = Field(2.0, gt=0)
    memory: str = "2g"
    pids_limit: int = Field(512, ge=16)
    read_only_stacks: list[str] = Field(default_factory=lambda: ["go", "python", "node", "ruby"])
    tmpfs_size: str = "1g"
    user: str = "auto"  # "auto" = owner uid:gid of the worktree; or "uid:gid"
    env_allow: list[str] = Field(default_factory=lambda: list(DEFAULT_ENV_ALLOW))  # name globs
    pass_env: list[str] = Field(default_factory=list)  # host env names forwarded (still allowlisted)
    caches: dict[str, dict[str, str]] = Field(default_factory=lambda: dict(DEFAULT_CACHES))
    dockerfiles_dir: Path | None = None  # default: <repo>/docker
    build_args: list[str] = Field(default_factory=list)  # extra `docker build` args (e.g. --network host)


class SandboxError(ValueError):
    pass


def filter_env(env: Mapping[str, str], allow: list[str]) -> tuple[dict[str, str], list[str]]:
    """(kept, dropped names): kept = allowlisted names that do not look like secrets."""
    kept, dropped = {}, []
    for k, v in env.items():
        if SECRET_RE.search(k) or not any(fnmatch.fnmatchcase(k, p) for p in allow) or "\0" in v:
            dropped.append(k)
        else:
            kept[k] = v
    return kept, sorted(dropped)


def detect_stack(cwd: Path) -> str | None:
    for marker, stack in STACK_MARKERS:
        if (cwd / marker).is_file():
            return stack
    return None


def owner_of(path: Path) -> str:
    st = path.stat()
    return f"{st.st_uid}:{st.st_gid}"


def _mount(m: str) -> str:
    parts = m.split(":")
    if len(parts) not in (2, 3) or "," in m or (len(parts) == 3 and parts[2] not in ("ro", "rw")):
        raise SandboxError(f"bad mount {m!r} (want src:dst[:ro|rw])")
    src, dst = parts[0], parts[1]
    if not (src.startswith("/") or _VOLUME_RE.match(src)) or not dst.startswith("/") or "docker.sock" in src:
        raise SandboxError(f"mount not allowed: {m!r}")
    return m


class DockerSandbox:
    def __init__(
        self,
        proc: Proc,
        cfg: SandboxConfig | None = None,
        *,
        owner: Callable[[Path], str] = owner_of,
        host_env: Mapping[str, str] | None = None,
    ) -> None:
        self.proc = proc
        self.cfg = cfg or SandboxConfig(kind="docker")
        self.owner = owner
        self.host_env = os.environ if host_env is None else host_env

    def image_for(self, spec: ExecSpec) -> tuple[str, str | None]:
        """(image, stack). `spec.image` may be a stack name or an image reference."""
        stack = spec.image or detect_stack(spec.cwd) or self.cfg.default_stack
        if stack is None:
            raise SandboxError(f"no image: no stack given or detected in {spec.cwd}")
        if stack in self.cfg.images or stack in self.cfg.caches or ("/" not in stack and ":" not in stack):
            return self.cfg.images.get(stack, f"{self.cfg.image_prefix}{stack}:latest"), stack
        return stack, None  # an explicit image reference

    def argv(self, spec: ExecSpec, name: str) -> list[str]:
        if (spec.argv is None) == (spec.shell is None):
            raise SandboxError("ExecSpec needs exactly one of argv or shell")
        image, stack = self.image_for(spec)
        c = self.cfg
        user = self.owner(spec.cwd) if c.user == "auto" else c.user
        out = [c.binary, "run", "--rm", "--init", "--name", name,
               "--network", "none" if spec.network == "none" else "bridge",
               "--cpus", str(c.cpus), "--memory", c.memory, "--pids-limit", str(c.pids_limit),
               "--user", user, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--tmpfs", f"/tmp:rw,exec,nosuid,size={c.tmpfs_size}",
               "-v", f"{spec.cwd.resolve()}:/work", "-w", "/work"]  # fmt: skip
        if stack in c.read_only_stacks:
            out.append("--read-only")
        for vol, dst in c.caches.get(stack or "", {}).items():
            out += ["-v", f"{_mount(f'{vol}:{dst}')}"]
        for m in spec.mounts:
            out += ["-v", _mount(m)]
        host = {k: self.host_env[k] for k in c.pass_env if k in self.host_env}
        env, dropped = filter_env({**host, **spec.env}, c.env_allow)
        if dropped:
            log.info("sandbox env dropped: %s", ", ".join(dropped))  # names only, never values
        for k, v in sorted({"HOME": "/tmp", **env}.items()):
            out += ["-e", f"{k}={v}"]
        out.append(image)
        out += list(spec.argv) if spec.argv is not None else ["sh", "-c", spec.shell or ""]
        return out

    def exec(self, spec: ExecSpec) -> ExecResult:
        name = new_id("factory-sbx-").lower()
        argv = self.argv(spec, name)
        r = self.proc.run(argv, cwd=spec.cwd, timeout_s=spec.timeout_s)
        if r.timed_out:
            k = self.proc.run([self.cfg.binary, "kill", name], cwd=spec.cwd, timeout_s=30)
            log.warning("sandbox %s timed out after %ss; docker kill → %s", name, spec.timeout_s, k.exit_code)
        return r
