"""OPERATIONS' smoke step on the config `factory init` writes (every block, durable worker, sqlite queue),
with the local sandbox: the `good` solutions pass (verify judges them too), the cheats fail with exit 1."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.skipif(shutil.which("go") is None, reason="needs the go toolchain")

PLUGINS = [f"factory.{p}" for p in ("verify", "cost", "trace", "sandbox", "queue", "evals", "learning")]


def factory(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "factory.cli", *args], capture_output=True, text=True,
                          timeout=900, cwd=tmp_path)  # fmt: skip


@pytest.mark.timeout(1200)
@pytest.mark.parametrize(("solution", "rc", "passed"), [("good", 0, 4), ("cheat", 1, 0)])
def test_smoke_suite_on_the_shipped_config(tmp_path: Path, solution: str, rc: int, passed: int) -> None:
    cfg = tmp_path / "factory.yaml"
    assert factory(tmp_path, "--config", str(cfg), "init").returncode == 0
    doc = yaml.safe_load(cfg.read_text())
    assert doc["worker"]["kind"] == "durable" and doc["queue"]["kind"] == "sqlite"
    assert doc["plugins"] == PLUGINS
    doc["sandbox"] = {"kind": "local"}  # no docker images in the fast suite (tests/integration docker tests)
    cfg.write_text(yaml.safe_dump(doc))
    res = factory(tmp_path, "--config", str(cfg), "evals", "run", "--suite", "smoke", "--variant", solution,
                  "--fake", "--solution", solution)  # fmt: skip
    assert res.returncode == rc, res.stdout + res.stderr[-2000:]
    summary = json.loads(res.stdout.strip().splitlines()[-1])
    assert (summary["tasks"], summary["passed"]) == (4, passed), res.stdout
    outcomes = [ln.split()[2] for ln in res.stdout.splitlines() if ln.startswith(("PASS ", "FAIL "))]
    assert len(outcomes) == 4 and "error" not in outcomes, res.stdout  # no harness crash (merged worktrees)
