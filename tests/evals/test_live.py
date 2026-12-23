"""Real golden run with `claude -p` (needs an authenticated claude CLI and go). Never runs in check.sh."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.golden import load_task
from factory.evals.harness import Harness
from factory.store import Store
from factory.store.learning import EvalRepo
from factory.system import SubprocessProc, SystemClock

pytestmark = pytest.mark.live


@pytest.mark.skipif(
    shutil.which("claude") is None or shutil.which("go") is None, reason="needs claude and go"
)
def test_live_go_chunk(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "evals.db")
    try:
        h = Harness(
            {"state_dir": "./unused", "runner": {"kind": "claude_code"}},
            tmp_path,
            EvalRepo(store.db),
            tmp_path / "work",
            clock=SystemClock(),
            proc=SubprocessProc(),
            max_steps=20,
        )
        _, [r] = h.run_suite("smoke", [load_task(DEFAULT_GOLDEN / "smoke" / "go-chunk")], "live")
    finally:
        store.close()
    assert r.rounds >= 1 and r.cost_usd > 0
    assert r.outcome in ("done", "human", "budget", "stalled", "max_steps")
