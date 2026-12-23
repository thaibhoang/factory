from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml


def factory(cfg: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(Path(sys.executable).parent / "factory"), "-c", str(cfg), *args],
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip


def test_pause_resume_status(tmp_path: Path) -> None:
    cfg = tmp_path / "factory.yaml"
    data = {"state_dir": "state", "plugins": ["factory.queue", "factory.sandbox"], "queue": {}}
    cfg.write_text(yaml.safe_dump(data))
    assert factory(cfg, "queue", "pause").stdout.strip() == "queue paused"
    st = factory(cfg, "queue", "status")
    assert st.returncode == 0 and json.loads(st.stdout)["paused"] is True
    assert factory(cfg, "queue", "resume").returncode == 0
    assert json.loads(factory(cfg, "queue", "status").stdout)["paused"] is False
    assert factory(cfg, "queue", "cancel", "J-nope").returncode == 1
    assert factory(cfg, "sandbox", "build-images", "--stack", "cobol").returncode == 2
    out = factory(
        cfg, "queue", "mark-merged", "demo", "T-001-02"
    )  # no project/branch: the record cannot count
    assert out.returncode == 1 and "does not count as merged" in out.stderr
    assert factory(cfg, "queue", "mark-merged", "demo", "FEAT-001").returncode == 2
