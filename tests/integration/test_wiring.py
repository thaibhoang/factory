"""Seams between blocks that only meet in a full config (regressions found by the integration build)."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.queue.mergeq import plugin_verifier
from factory.sandbox import _docker
from factory.sandbox.docker import SandboxError
from factory.system import LocalSandbox, SubprocessProc
from tests.fakes import make_config, make_services


def test_merge_queue_gets_a_merge_verifier_from_the_verify_plugin(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["factory.verify", "factory.queue"])
    proc = SubprocessProc()
    fn = plugin_verifier(cfg, LocalSandbox(proc), proc)
    assert fn is not None and fn.__name__ == "verify_merge"  # (project, worktree, base) -> (ok, summary)
    assert plugin_verifier(make_config(tmp_path, plugins=["factory.queue"]), LocalSandbox(proc), proc) is None


def test_docker_sandbox_mounts_verify_caches_but_not_the_rest_of_the_state_dir(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["factory.sandbox"], sandbox={"kind": "docker"})
    s = make_services(tmp_path, cfg)
    sb = _docker(cfg, s)  # type: ignore[arg-type]
    from factory.sandbox.docker import _mount

    cache = cfg.state_dir / "verify" / "cache" / "go"
    assert _mount(f"{cache}:{cache}", sb.deny, sb.allow).startswith(str(cache))
    for bad in (cfg.state_dir, cfg.state_dir / "transcripts", cfg.state_dir / "verify"):
        with pytest.raises(SandboxError):
            _mount(f"{bad}:/x", sb.deny, sb.allow)
    s.store.close()
