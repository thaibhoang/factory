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
import socket
from collections.abc import Callable, Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from factory.ids import new_id
from factory.models import ExecResult, ExecSpec, OutageInfo
from factory.ports import Outage, Proc

log = logging.getLogger(__name__)

SECRET_RE = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)
_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
NOBODY = "65534:65534"
LABEL = "factory.sandbox"  # every sandbox container; `<LABEL>.owner` = host:pid of the process that ran it
# host paths never mounted (nor any ancestor of them: "/" or "/var" would expose /var/run/docker.sock)
DENY_MOUNTS: tuple[str, ...] = (
    "/run", "/var/run", "/var/lib/docker", "/proc", "/sys", "/dev", "/etc", "/boot", "/root"
)  # fmt: skip
PROFILE_STACKS = {"ts": "node", "rails": "ruby"}  # verify profiles whose image stack has another name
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
# VERIFY_*: set by the verify block itself (cache, deps and interpreter paths); its checks need them
DEFAULT_ENV_ALLOW = ["LANG", "LC_*", "TZ", "CI", "BASE", "GO*", "CGO_ENABLED", "PYTHON*", "PIP_*", "PYTEST_*",
                     "NODE_ENV", "NPM_CONFIG_*", "BUNDLE_*", "RAILS_ENV", "RACK_ENV",
                     "VERIFY_*"]  # fmt: skip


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
    read_only_stacks: list[str] = Field(
        default_factory=lambda: ["finamate", "go", "python", "python-ts", "node", "ruby"]
    )
    tmpfs_size: str = "1g"
    user: str = "auto"  # "auto" = owner uid:gid of the worktree; or "uid:gid"
    env_allow: list[str] = Field(default_factory=lambda: list(DEFAULT_ENV_ALLOW))  # name globs
    pass_env: list[str] = Field(default_factory=list)  # host env names forwarded (still allowlisted)
    caches: dict[str, dict[str, str]] = Field(default_factory=lambda: dict(DEFAULT_CACHES))
    deny_mounts: list[str] = Field(default_factory=list)  # extra host paths never mounted
    dockerfiles_dir: Path | None = None  # default: <repo>/docker
    build_args: list[str] = Field(default_factory=list)  # extra `docker build` args (e.g. --network host)


_DAEMON_RE = re.compile(r"docker (API|daemon)|response from daemon", re.I)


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
    """uid:gid of the worktree owner; a root-owned worktree maps to nobody (the container never runs as root
    unless `user` is set explicitly)."""
    st = path.stat()
    return NOBODY if st.st_uid == 0 else f"{st.st_uid}:{st.st_gid}"


def _inside(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


def _mount(
    m: str, deny: tuple[str, ...] | list[str] = DENY_MOUNTS, allow: tuple[str, ...] | list[str] = ()
) -> str:
    """Validated `-v` value: a named volume or an absolute host path that neither is, lies inside, nor
    contains a denied path. Paths are normalised (`..`, `//`) before the check. A path inside an `allow`
    root (e.g. verify's caches under the denied state dir) may lie inside a configured denied path, never
    inside or around a built-in one (DENY_MOUNTS)."""
    parts = m.split(":")
    if len(parts) not in (2, 3) or "," in m or (len(parts) == 3 and parts[2] not in ("ro", "rw")):
        raise SandboxError(f"bad mount {m!r} (want src:dst[:ro|rw])")
    src, dst = parts[0], parts[1]
    if not dst.startswith("/"):
        raise SandboxError(f"mount target must be absolute: {m!r}")
    if _VOLUME_RE.match(src):
        return m
    if not src.startswith("/"):
        raise SandboxError(f"mount source must be absolute or a volume name: {m!r}")
    norm = os.path.normpath(src)
    norm = "/" + norm.lstrip("/")  # normpath keeps a leading "//"
    allowed = any(_inside(norm, os.path.normpath(a)) for a in allow if a)
    checked = [d for d in deny if d and not (allowed and d not in DENY_MOUNTS and _inside(norm, d))]
    if "docker.sock" in norm or any(_inside(norm, d) or _inside(d, norm) for d in checked):
        raise SandboxError(f"mount not allowed: {m!r}")
    return ":".join([norm, *parts[1:]])


class DockerSandbox:
    def __init__(
        self,
        proc: Proc,
        cfg: SandboxConfig | None = None,
        *,
        owner: Callable[[Path], str] = owner_of,
        host_env: Mapping[str, str] | None = None,
        extra_deny: tuple[str, ...] = (),
        extra_allow: tuple[str, ...] = (),
    ) -> None:
        self.proc = proc
        self.cfg = cfg or SandboxConfig(kind="docker")
        self.owner = owner
        self.host_env = os.environ if host_env is None else host_env
        home = self.host_env.get("HOME")
        self.deny = (*DENY_MOUNTS, *self.cfg.deny_mounts, *extra_deny, *([home] if home else []))
        self.allow = extra_allow

    def image_for(self, spec: ExecSpec) -> tuple[str, str | None]:
        """(image, stack). `spec.image` may be a stack name or an image reference."""
        stack = spec.image or detect_stack(spec.cwd) or self.cfg.default_stack
        stack = PROFILE_STACKS.get(stack or "", stack)  # verify profile name → image stack
        if stack is None:
            raise SandboxError(f"no image: no stack given or detected in {spec.cwd}")
        if stack in self.cfg.images or stack in self.cfg.caches or ("/" not in stack and ":" not in stack):
            return self.cfg.images.get(stack, f"{self.cfg.image_prefix}{stack}:latest"), stack
        return stack, None  # an explicit image reference

    def argv(self, spec: ExecSpec, name: str) -> list[str]:
        return self.command(spec, name)[0]

    def command(self, spec: ExecSpec, name: str) -> tuple[list[str], dict[str, str]]:
        """(argv, env for the docker CLI). Env values never go into argv (`ps`, ExecResult.cmd): the
        container gets `-e NAME`, docker reads the value from its own environment."""
        if (spec.argv is None) == (spec.shell is None):
            raise SandboxError("ExecSpec needs exactly one of argv or shell")
        image, stack = self.image_for(spec)
        c = self.cfg
        user = self.owner(spec.cwd) if c.user == "auto" else c.user
        out = [c.binary, "run", "--rm", "--init", "--pull", "never", "--name", name,
               "--label", f"{LABEL}=1", "--label", f"{LABEL}.owner={socket.gethostname()}:{os.getpid()}",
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
            out += ["-v", _mount(m, self.deny, self.allow)]
        host = {k: self.host_env[k] for k in c.pass_env if k in self.host_env}
        env, dropped = filter_env({**host, **spec.env}, c.env_allow)
        if dropped:
            log.info("sandbox env dropped: %s", ", ".join(dropped))  # names only, never values
        env.pop("HOME", None)
        out += ["-e", "HOME=/tmp"]  # a constant: HOME must not change for the docker CLI itself
        for k in sorted(env):
            out += ["-e", k]
        out.append(image)
        out += list(spec.argv) if spec.argv is not None else ["sh", "-c", spec.shell or ""]
        return out, env

    def exec(self, spec: ExecSpec) -> ExecResult:
        name = new_id("factory-sbx-").lower()
        argv, env = self.command(spec, name)
        r = self.proc.run(argv, cwd=spec.cwd, env=env or None, timeout_s=spec.timeout_s)
        if r.timed_out:
            k = self.proc.run([self.cfg.binary, "kill", name], cwd=spec.cwd, timeout_s=30)
            log.warning("sandbox %s timed out after %ss; docker kill → %s", name, spec.timeout_s, k.exit_code)
        elif r.exit_code in (125, 127) or (r.exit_code != 0 and _DAEMON_RE.search(r.stderr)):
            self.check(counts=True)  # docker or the checked code? The code can print anything: ask docker
            if r.exit_code == 125 and "response from daemon" in r.stderr:  # e.g. the image is missing
                raise Outage(OutageInfo(kind="docker", reason=r.stderr.strip()[:300], counts=True))
        return r

    def check(self, *, counts: bool = False) -> None:
        """Raise Outage when the docker daemon does not answer."""
        r = self.proc.run(
            [self.cfg.binary, "version", "--format", "{{.Server.Version}}"], cwd=Path.cwd(), timeout_s=30
        )
        if r.exit_code != 0:
            why = f"docker does not answer: {(r.stderr or r.stdout).strip()[:250]}"
            raise Outage(OutageInfo(kind="docker", reason=why, counts=counts))

    def reap_orphans(self) -> list[str]:
        """Kill sandbox containers whose owner process (on this host) is gone, e.g. after a SIGKILLed worker.
        Returns the killed container ids."""
        r = self.proc.run(
            [self.cfg.binary, "ps", "--filter", f"label={LABEL}", "--format",
             f'{{{{.ID}}}} {{{{.Label "{LABEL}.owner"}}}}'],
            cwd=Path.cwd(), timeout_s=30,
        )  # fmt: skip
        if r.exit_code != 0:
            return []
        host, killed = socket.gethostname(), []
        for line in r.stdout.splitlines():
            cid, _, owner = line.strip().partition(" ")
            h, _, pid = owner.rpartition(":")
            if not cid or h != host or not pid.isdigit() or _alive(int(pid)):
                continue
            if self.proc.run([self.cfg.binary, "kill", cid], cwd=Path.cwd(), timeout_s=30).exit_code == 0:
                killed.append(cid)
        if killed:
            log.warning("killed %d orphaned sandbox containers", len(killed))
        return killed


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
