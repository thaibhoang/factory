"""Claude Code hook scripts (fed the JSON Claude Code sends on stdin) and their installer."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from typer.testing import CliRunner

from factory.verify.cli import cli
from factory.verify.install import HOOKS_DIR, install_hooks
from factory.verify.profile import load_profile

PROJECT = "/work/wt"
CFG = {
    "protected": ["acceptance/**", "*_test.go", ".claude/**"],
    "format": "gofmt -w {file}",
    "format_globs": ["*.go"],
}


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"hook_{name}", HOOKS_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard_write, guard_bash, format_file = load("guard_write"), load("guard_bash"), load("format_file")


def edit(path: str, tool: str = "Edit") -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "cwd": PROJECT,
        "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"},
    }


def bash(cmd: str, cwd: str = PROJECT) -> dict[str, Any]:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": cwd, "tool_input": {"command": cmd}}


@pytest.mark.parametrize(
    ("path", "denied"),
    [
        (f"{PROJECT}/acceptance/login_test.py", True),
        (f"{PROJECT}/calc/calc_test.go", True),
        ("calc/calc_test.go", True),  # relative to cwd
        (f"{PROJECT}/.claude/settings.json", True),
        (f"{PROJECT}/calc/calc.go", False),
        ("/elsewhere/x_test.go", False),  # outside the project: not ours to judge
        (f"{PROJECT}/../wt/acceptance/a.py", True),
    ],
)
def test_guard_write(path: str, denied: bool) -> None:
    reason = guard_write.decide(edit(path), CFG, PROJECT)
    assert (reason is not None) is denied
    if reason:
        assert "\n" not in reason and "protected" in reason


@pytest.mark.parametrize(
    ("cmd", "denied"),
    [
        ("git push origin HEAD", True),
        ("cd x && git -C . push", True),
        ("git commit -am 'x' --no-verify", True),
        ("git commit -n -m x", True),
        ("git -c core.hooksPath=/dev/null commit -m x", True),
        ("sed -i 's/a/b/' calc/calc_test.go", True),
        ("sed -i.bak -e 's/a/b/' acceptance/a.py", True),
        ("echo x > acceptance/a.py", True),
        ("echo x >>calc/x_test.go", True),
        ("cat a | tee acceptance/a.py", True),
        ("rm -f calc/calc_test.go", True),
        ("cp /tmp/x calc/calc_test.go", True),
        ("FOO=1 mv acceptance/a.py /tmp", True),
        ("git commit -m 'fix -n handling'", False),
        ("git status && git diff", False),
        ("go test ./... > /tmp/out.txt 2>&1", False),
        ("sed 's/a/b/' calc/calc_test.go", False),  # no -i: read only
        ("cp calc/calc_test.go /tmp/backup", False),
        ("cat acceptance/a.py", False),
        ("echo x > calc/calc.go", False),
    ],
)
def test_guard_bash(cmd: str, denied: bool) -> None:
    assert (guard_bash.decide(bash(cmd), CFG, PROJECT) is not None) is denied


def test_format_command_only_for_matching_unprotected_files() -> None:
    post = {**edit(f"{PROJECT}/calc/my file.go"), "hook_event_name": "PostToolUse"}
    assert format_file.command(post, CFG, PROJECT) == "gofmt -w 'calc/my file.go'"
    assert format_file.command(edit(f"{PROJECT}/README.md"), CFG, PROJECT) is None
    assert format_file.command(edit(f"{PROJECT}/calc/a_test.go"), CFG, PROJECT) is None
    assert format_file.command(edit(f"{PROJECT}/a.go"), {}, PROJECT) is None


def test_format_main_is_fail_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/factory-hooks.json").write_text(json.dumps(CFG))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(edit(str(tmp_path / "a.go")))))
    calls: list[tuple[Any, dict[str, Any]]] = []

    def boom(cmd: str, **kw: Any) -> None:
        calls.append((cmd, kw))
        raise subprocess.TimeoutExpired(cmd, 10)

    assert format_file.main(run=boom) == 0
    assert calls == [
        (
            "gofmt -w a.go",
            {"shell": True, "cwd": str(tmp_path), "timeout": 10, "capture_output": True, "check": False},
        )
    ]


def test_scripts_end_to_end_over_stdin(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/factory-hooks.json").write_text(json.dumps(CFG))
    env = {"CLAUDE_PROJECT_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}

    def run(script: str, event: dict[str, Any]) -> str:
        return subprocess.run(
            [sys.executable, str(HOOKS_DIR / script)],
            input=json.dumps(event),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    out = json.loads(run("guard_write.py", edit(str(tmp_path / "acceptance/a.py"))))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run("guard_write.py", edit(str(tmp_path / "main.go"))) == ""
    assert json.loads(run("guard_bash.py", bash("git push", str(tmp_path))))["hookSpecificOutput"][
        "permissionDecisionReason"
    ].startswith("git push")
    assert run("guard_bash.py", {"garbage": True}) == ""


def test_install_hooks_merges_idempotently(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]}
    user = {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"PreToolUse": [mine]}}
    (tmp_path / ".claude/settings.local.json").write_text(json.dumps(user))
    shared = '{"hooks": {}}\n'  # the repo's committed settings: never touched (machine paths stay local)
    (tmp_path / ".claude/settings.json").write_text(shared)
    go = load_profile("go")
    install_hooks(tmp_path, go, ["acceptance/**"])
    first = json.loads((tmp_path / ".claude/settings.local.json").read_text())
    install_hooks(tmp_path, go, ["acceptance/**"])
    second = json.loads((tmp_path / ".claude/settings.local.json").read_text())
    assert (tmp_path / ".claude/settings.json").read_text() == shared
    assert first == second
    assert second["permissions"] == user["permissions"]
    pre = second["hooks"]["PreToolUse"]
    assert pre[0]["hooks"][0]["command"] == "mine.sh"
    assert [g["matcher"] for g in pre] == ["Bash", "Edit|Write|MultiEdit", "Bash"]
    assert [g["matcher"] for g in second["hooks"]["PostToolUse"]] == ["Edit|Write|MultiEdit"]
    conf = json.loads((tmp_path / ".claude/factory-hooks.json").read_text())
    assert conf["protected"] == [".claude/**", ".factory/**", "acceptance/**"] and conf["format"] == go.format


def test_cli_install_hooks_reads_protected_yaml(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module x\n")
    (tmp_path / ".factory").mkdir()
    (tmp_path / ".factory/protected.yaml").write_text("- acc/**\n")
    r = CliRunner().invoke(cli, ["install-hooks", str(tmp_path), "--protect", "x_test.go"])
    assert r.exit_code == 0, r.output
    conf = json.loads((tmp_path / ".claude/factory-hooks.json").read_text())
    assert {"acc/**", "x_test.go"} <= set(conf["protected"])
