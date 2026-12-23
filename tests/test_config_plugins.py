"""Config loading, plugin sections, providers, hook dispatch and the CLI."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory import cli as cli_mod
from factory.config import ConfigError, load_config
from factory.hooks import HookRegistry
from factory.models import Event, ExecSpec
from factory.plugins import PluginError
from tests import sample_plugin
from tests.fakes import T0, make_config, make_services


def test_defaults_merge_per_role(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, roles={"dev": {"model": "opus"}})
    assert cfg.role("dev").model == "opus" and cfg.role("dev").max_turns == 60
    assert cfg.role("ba").model == "opus" and cfg.role("ba").effort == "high"
    assert cfg.role("qa").effort == "low" and cfg.role("gate_code").model == "sonnet"
    assert cfg.state_dir == (tmp_path / "state").resolve()


def test_unknown_top_level_key_is_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown config keys: verify"):
        make_config(tmp_path, verify={"x": 1})
    with pytest.raises(ConfigError):
        make_config(tmp_path, runner={"kind": "claude_code", "bogus": 1})


def test_missing_plugin_module_is_error(tmp_path: Path) -> None:
    with pytest.raises(PluginError):
        make_config(tmp_path, plugins=["factory.nope"])


def test_plugin_section_provider_and_hooks(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, plugins=["tests.sample_plugin"], sandbox={"kind": "echo", "level": 3})
    assert cfg.section("sandbox").level == 3
    with pytest.raises(ConfigError):
        make_config(tmp_path, plugins=["tests.sample_plugin"], sandbox={"level": "high"})
    s = make_services(tmp_path, cfg)
    assert s.sandbox.exec(ExecSpec(argv=("ls",), cwd=tmp_path)).stdout == "echo"
    sample_plugin.SEEN.clear()
    s.events.emit(Event(id="E1", ts=T0, kind="x", project="demo"))
    assert [e.id for e in sample_plugin.SEEN] == ["E1"] and len(s.store.events.list()) == 1


def test_unknown_provider_is_error(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, context={"kind": "nope"})
    with pytest.raises(ValueError, match="no context provider named 'nope'"):
        make_services(tmp_path, cfg)


def test_observer_errors_are_swallowed() -> None:
    reg = HookRegistry()

    def bad(e: Event) -> None:
        raise RuntimeError("x")

    seen: list[str] = []
    reg.add_on_event(bad)
    reg.add_on_event(lambda e: seen.append(e.id))
    reg.dispatch_event(Event(id="E", ts=T0, kind="k", project="p"))
    assert seen == ["E"]


def test_cli_help_init_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    assert runner.invoke(cli_mod.app, ["--help"]).exit_code == 0
    path = tmp_path / "factory.yaml"
    r = runner.invoke(cli_mod.app, ["--config", str(path), "init"])
    assert r.exit_code == 0, r.output
    assert load_config(path).runner.kind == "claude_code"
    assert (tmp_path / "state").is_dir()
    monkeypatch.setattr(cli_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    r = runner.invoke(cli_mod.app, ["--config", str(path), "doctor"])
    assert r.exit_code == 0, r.output
    assert "[ok] config" in r.output and "[ok] claude" in r.output and "[ok] state dir" in r.output
    monkeypatch.setattr(cli_mod.shutil, "which", lambda name: None)
    r = runner.invoke(cli_mod.app, ["--config", str(path), "doctor"])
    assert r.exit_code == 1 and "[FAIL] claude" in r.output


def test_cli_mounts_plugin_cli(tmp_path: Path) -> None:
    path = tmp_path / "factory.yaml"
    path.write_text("state_dir: ./state\nplugins: [tests.sample_plugin]\n")
    cli_mod._mount_plugins(["--config", str(path), "sandbox", "hello"])
    r = CliRunner().invoke(cli_mod.app, ["--config", str(path), "sandbox", "hello"])
    assert r.exit_code == 0 and "hello from sample" in r.output


def test_cli_run_stage_with_fake_runner(tmp_path: Path) -> None:
    from tests.helpers import ho

    repo = tmp_path / "repo"
    repo.mkdir()
    script = tmp_path / "script.yaml"
    import yaml

    text = ho("FEAT-001", "ba", "gate_spec", "needs_review")
    script.write_text(yaml.safe_dump([{"role": "ba", "text": text, "cost_usd": 0.01}]))
    path = tmp_path / "factory.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "state_dir": "./state",
                "runner": {"kind": "fake", "script": "script.yaml"},
                "projects": {"demo": {"repo_path": str(repo)}},
            }
        )
    )
    r = CliRunner().invoke(
        cli_mod.app,
        ["--config", str(path), "run-stage", "--project", "demo", "--role", "ba", "--subject", "FEAT-001"],
    )
    assert r.exit_code == 0, r.output
    assert '"next_role": "gate_spec"' in r.output
