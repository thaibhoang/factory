"""The smoke suite's `good` solutions pass with every plugin loaded (verify judges them), local sandbox."""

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


@pytest.mark.timeout(900)
def test_smoke_suite_good_solutions_pass_under_verify(tmp_path: Path) -> None:
    doc = {"state_dir": "./state", "plugins": PLUGINS, "runner": {"kind": "fake"}, "projects": {},
           "sandbox": {"kind": "local"}, "queue": {"kind": "sqlite"}}  # fmt: skip
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(yaml.safe_dump(doc))
    args = ["--config", str(cfg), "evals", "run", "--suite", "smoke", "--variant", "good", "--fake"]
    res = subprocess.run([sys.executable, "-m", "factory.cli", *args], capture_output=True, text=True,
                         timeout=900, cwd=tmp_path)  # fmt: skip
    assert res.returncode == 0, res.stdout + res.stderr[-2000:]
    summary = json.loads(res.stdout.strip().splitlines()[-1])
    assert summary["passed"] == summary["tasks"] >= 4, res.stdout
