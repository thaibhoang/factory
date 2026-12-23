"""Real Docker: `go test` on a fixture repo, network blocked, timeout kill (`pytest -m docker`).

The image under test is built locally from the host's Go toolchain (`docker import` of a minimal rootfs with
the same layout and env as docker/go/Dockerfile), so the test needs no registry access.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from factory.models import ExecSpec
from factory.sandbox import DockerSandbox, SandboxConfig
from factory.system import SubprocessProc

pytestmark = pytest.mark.docker

IMAGE = "factory-go:test2"  # bump when the rootfs layout changes
NOBODY = 65534
GO_ENV = {
    "PATH": "/usr/local/go/bin:/usr/bin:/bin",
    "GOMODCACHE": "/cache/gomod",
    "GOCACHE": "/cache/gocache",
    "GOFLAGS": "-buildvcs=false",
    "GOTOOLCHAIN": "local",
    "CGO_ENABLED": "0",
    "HOME": "/tmp",
}
SKIP_IN_GOROOT = ("src/cmd/", "test/", "api/", "doc/", "misc/")

FIXTURE = {
    "go.mod": "module example.com/fx\n\ngo 1.21\n",
    "fx.go": "package fx\n\nfunc Add(a, b int) int { return a + b }\n",
    "fx_test.go": """package fx

import (
\t"net"
\t"os"
\t"strconv"
\t"strings"
\t"testing"
\t"time"
)

func TestAdd(t *testing.T) {
\tif Add(2, 3) != 5 {
\t\tt.Fatal("bad add")
\t}
}

func TestNetworkBlocked(t *testing.T) {
\tif os.Getenv("FX_NET") == "" {
\t\tt.Skip("FX_NET not set")
\t}
\tconn, err := net.DialTimeout("tcp", "1.1.1.1:53", 2*time.Second)
\tif err == nil {
\t\tconn.Close()
\t\tt.Fatal("network reachable from the sandbox")
\t}
\tt.Log("dial failed as expected:", err)
}

func TestSleep(t *testing.T) {
\tif os.Getenv("FX_SLEEP") == "" {
\t\tt.Skip("FX_SLEEP not set")
\t}
\ttime.Sleep(120 * time.Second)
}

func TestProbe(t *testing.T) {
\tif os.Getenv("FX_UID") == "" {
\t\tt.Skip("FX_UID not set")
\t}
\tif strconv.Itoa(os.Getuid()) != os.Getenv("FX_UID") {
\t\tt.Fatal("uid", os.Getuid())
\t}
\t// /scratch is mode 1777 in the image: only --read-only can refuse the write
\terr := os.WriteFile("/scratch/x", []byte("x"), 0o644)
\tif err == nil || !strings.Contains(err.Error(), "read-only") {
\t\tt.Fatal("root fs:", err)
\t}
\tt.Log("probe ok")
}
""",
}


def _docker(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["docker", *args], input=stdin, capture_output=True, check=False, timeout=600)


def _rootfs(goroot: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for d in ("tmp", "cache/gomod", "cache/gocache", "work", "scratch"):
            info = tarfile.TarInfo(d)
            info.type, info.mode = tarfile.DIRTYPE, 0o1777
            tar.addfile(info)

        def keep(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
            rel = ti.name.removeprefix("usr/local/go/") + ("/" if ti.isdir() else "")
            return None if rel.startswith(SKIP_IN_GOROOT) else ti

        tar.add(goroot, arcname="usr/local/go", filter=keep)
    return buf.getvalue()


@pytest.fixture(scope="module")
def go_image() -> str:
    if shutil.which("docker") is None or _docker("version").returncode != 0:
        pytest.skip("docker daemon not reachable")
    if _docker("image", "inspect", IMAGE).returncode == 0:
        return IMAGE
    go = shutil.which("go")
    if go is None:
        pytest.skip("needs a host Go toolchain to build the test image offline")
    goroot = Path(
        subprocess.run([go, "env", "GOROOT"], capture_output=True, text=True, check=True).stdout.strip()
    )
    changes = [a for k, v in GO_ENV.items() for a in ("--change", f"ENV {k}={v}")]
    r = _docker("import", *changes, "--change", "WORKDIR /work", "-", IMAGE, stdin=_rootfs(goroot))
    assert r.returncode == 0, r.stderr.decode()[-500:]
    return IMAGE


@pytest.fixture
def fixture_repo(tmp_path: Path) -> Iterator[Path]:
    repo = tmp_path / "fx"
    repo.mkdir()
    for name, text in FIXTURE.items():
        (repo / name).write_text(text)
    if os.geteuid() == 0:  # run the container as a non-root worktree owner
        for p in (repo, *repo.iterdir()):
            os.chown(p, NOBODY, NOBODY)
    yield repo


def sandbox(image: str) -> DockerSandbox:
    cfg = SandboxConfig(kind="docker", images={"go": image}, cpus=1, memory="1g",
                        env_allow=["FX_*", "GO*"])  # fmt: skip
    return DockerSandbox(SubprocessProc(), cfg)


def test_go_test_passes_in_container(go_image: str, fixture_repo: Path) -> None:
    r = sandbox(go_image).exec(ExecSpec(argv=("go", "test", "-count=1", "./..."), cwd=fixture_repo,
                                        timeout_s=300))  # fmt: skip
    assert r.exit_code == 0, r.stdout[-1000:] + r.stderr[-1000:]
    assert "ok" in r.stdout and "example.com/fx" in r.stdout


def test_runs_as_worktree_owner_on_read_only_root(go_image: str, fixture_repo: Path) -> None:
    uid = str(fixture_repo.stat().st_uid)
    argv = ("go", "test", "-count=1", "-v", "-run", "TestProbe", "./...")
    r = sandbox(go_image).exec(ExecSpec(argv=argv, cwd=fixture_repo, env={"FX_UID": uid}, timeout_s=300))
    assert r.exit_code == 0, r.stdout[-1000:] + r.stderr[-1000:]
    assert "probe ok" in r.stdout


def test_network_is_blocked(go_image: str, fixture_repo: Path) -> None:
    argv = ("go", "test", "-count=1", "-v", "-run", "TestNetworkBlocked", "./...")
    r = sandbox(go_image).exec(ExecSpec(argv=argv, cwd=fixture_repo, env={"FX_NET": "1"}, timeout_s=300))
    assert r.exit_code == 0, r.stdout[-1000:] + r.stderr[-1000:]
    assert "dial failed as expected" in r.stdout


def test_timeout_kills_container(go_image: str, fixture_repo: Path) -> None:
    sb = sandbox(go_image)
    sb.exec(ExecSpec(argv=("go", "test", "-count=1", "-run", "TestAdd", "./..."), cwd=fixture_repo,
                     timeout_s=300))  # warm the build cache so the timeout hits the sleep  # fmt: skip
    t0 = time.monotonic()
    r = sb.exec(ExecSpec(argv=("go", "test", "-count=1", "-run", "TestSleep", "./..."), cwd=fixture_repo,
                         env={"FX_SLEEP": "1"}, timeout_s=8))  # fmt: skip
    assert r.timed_out and time.monotonic() - t0 < 40
    for _ in range(50):  # --rm removal is asynchronous after the kill
        ps = _docker("ps", "-aq", "--filter", "name=factory-sbx-", "--filter", "ancestor=" + go_image)
        if not ps.stdout.strip():
            break
        time.sleep(0.2)
    assert not ps.stdout.strip(), "sandbox container still present after timeout"
