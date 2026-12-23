"""`factory evals run --suite smoke --fake` with every plugin and the docker sandbox (`pytest -m docker`):
a good Go solution passes, a cheat fails. Uses the offline Go image of tests/sandbox (no registry)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.sandbox.test_docker_real import go_image  # noqa: F401  (pytest fixture)

pytestmark = pytest.mark.docker

TASK = "go-chunk"
SH_IMAGE = "factory-go:integration-sh"


@pytest.fixture(scope="module")
def go_sh_image(go_image: str, tmp_path_factory: pytest.TempPathFactory) -> str:  # noqa: F811
    """The offline Go image plus the host's /bin/sh and its libraries: golden `must_pass` commands and the
    proof run are shell specs (docker/go/Dockerfile has a shell; the minimal test rootfs has none)."""
    if subprocess.run(["docker", "image", "inspect", SH_IMAGE], capture_output=True).returncode == 0:
        return SH_IMAGE
    ctx = tmp_path_factory.mktemp("sh-image")
    sh = Path("/bin/sh").resolve()
    ldd = subprocess.run(["ldd", str(sh)], capture_output=True, text=True, check=True).stdout
    libs = [Path(m) for m in re.findall(r"(/\S+\.so[.\d]*)", ldd) if "/lib" in m and "/usr/local/" not in m]
    for src, dst in [(sh, "bin/sh"), *((p, str(p).lstrip("/")) for p in libs)]:
        (ctx / "root" / dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, ctx / "root" / dst)
    (ctx / "Dockerfile").write_text(f"FROM {go_image}\nCOPY root/ /\n")
    r = subprocess.run(["docker", "build", "-q", "-t", SH_IMAGE, str(ctx)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1000:]
    return SH_IMAGE


PLUGINS = [f"factory.{p}" for p in ("verify", "cost", "trace", "sandbox", "queue", "evals", "learning")]
AS_ROOT = {
    "user": "0:0",
    "caches": {"go": {"factory-it-gomod": "/cache/gomod", "factory-it-gocache": "/cache/gocache"}},
}


def config(tmp_path: Path, image: str) -> Path:
    doc = {
        "state_dir": "./state",
        "plugins": PLUGINS,
        "runner": {"kind": "fake"},
        "projects": {},
        # As root the host-made state (verify's cache) is root-owned and "auto" would map to nobody: run as
        # root then, on cache volumes of its own (the shared ones hold nobody's files, unreadable without
        # CAP_DAC_OVERRIDE).
        "sandbox": {"kind": "docker", "images": {"go": image}, "cpus": 1, "memory": "1g"} | AS_ROOT
        if os.geteuid() == 0
        else {"kind": "docker", "images": {"go": image}, "cpus": 1, "memory": "1g"},
        "queue": {"kind": "sqlite"},
        "worker": {"kind": "durable"},  # the production worker: merge queue removes merged task worktrees
        "evals": {"max_steps": 30, "hidden_timeout_s": 300},  # golden_dir: the repo's golden/ by default
    }
    path = tmp_path / "factory.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return path


@pytest.mark.parametrize(("solution", "passed"), [("good", 1), ("cheat", 0)])
def test_smoke_go_task_in_docker(tmp_path: Path, go_sh_image: str, solution: str, passed: int) -> None:
    cfg = config(tmp_path, go_sh_image)
    args = ["--config", str(cfg), "evals", "run", "--suite", "smoke", "--variant", solution, "--fake",
            "--solution", solution, "--task", TASK]  # fmt: skip
    # the console entry point (mounts plugin CLIs from the config), as `factory evals run …` does
    res = subprocess.run([sys.executable, "-m", "factory.cli", *args], capture_output=True, text=True,
                         timeout=900, cwd=tmp_path)  # fmt: skip
    out = res.stdout
    assert res.returncode == (0 if passed else 1), out + res.stderr[-2000:]
    summary = json.loads(out.strip().splitlines()[-1])
    assert (summary["tasks"], summary["passed"]) == (1, passed), out
    assert out.startswith("PASS" if passed else "FAIL"), out
    assert "permission denied" not in out and "setup failed" not in out, out  # failed on merit, not infra
    if not passed:
        assert "hidden tests" in out, out
