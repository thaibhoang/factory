"""Verify runner: real Go/Python fixture repos through LocalSandbox, plus scripted-sandbox edge cases."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory.models import ExecResult, ExecSpec
from factory.system import LocalSandbox, SubprocessProc
from factory.verify.cli import cli
from factory.verify.gate import GateRun, VerifyConfig, verify_worktree
from factory.verify.profile import Profile, load_profile
from factory.verify.runner import run_verify
from tests.verify.conftest import Repo

ENV = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}"}
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


def no_lint(p: Profile) -> Profile:  # golangci-lint is slow on a cold cache; covered by its parser test
    return p.model_copy(update={"steps": tuple(s for s in p.steps if s.name != "lint")})


def gate(repo: Repo, profile: Profile, tmp_path: Path, **kw: Any) -> GateRun:
    proc = SubprocessProc()
    return verify_worktree(
        sandbox=LocalSandbox(proc),
        worktree=repo.root,
        base=repo.manifest(),
        store=repo.store,
        profile=profile,
        vcfg=VerifyConfig(),
        log_dir=tmp_path / "logs",
        env=ENV,
        **kw,
    )


ADD = "package calc\n\nfunc Add(a, b int) int {\n\treturn a + b\n}\n"


def go_repo(repo: Repo) -> Repo:
    return (
        repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
        .write("calc/calc.go", ADD)
        .write(
            "calc/calc_test.go",
            'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n'
            '\tif Add(1, 2) != 3 {\n\t\tt.Errorf("Add(1, 2) = %d, want 3", Add(1, 2))\n\t}\n}\n',
        )
        .commit()
    )


@needs_go
def test_go_passing_then_broken_build_then_failing_test(repo: Repo, tmp_path: Path) -> None:
    go = no_lint(load_profile("go"))
    go_repo(repo).write("calc/calc.go", ADD.replace("func", "// Add adds.\nfunc"))
    g = gate(repo, go, tmp_path)
    assert g.outcome.passed, g.digest
    assert [s.status for s in g.report.steps] == ["pass", "pass", "pass"]

    repo.write("calc/sub.go", "package calc\n\nfunc Sub(a, b int) int {\n\treturn a - y\n}\n")
    g = gate(repo, go, tmp_path)
    assert not g.outcome.passed
    assert "calc/sub.go:4:13: undefined: y" in g.digest and len(g.digest) // 4 <= 1200
    assert g.outcome.findings[0].at == "calc/sub.go:4:13" and g.outcome.findings[0].id.startswith("V-build-")
    assert any(f.msg.endswith("same failure as an earlier step") for f in g.outcome.findings), g.digest
    assert (g.report.log_dir or tmp_path).joinpath("01-build.log").read_text().startswith("$ go build ./...")

    repo.rm("calc/sub.go").write("calc/calc.go", ADD.replace("a + b", "a - b"))
    g = gate(repo, go, tmp_path)
    assert not g.outcome.passed
    assert "calc_test.go:7: TestAdd: Add(1, 2) = -1, want 3" in g.digest


PY_TEST = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"


def py_repo(repo: Repo) -> Repo:
    return (
        repo.write("pyproject.toml", "[project]\nname = 'fx'\nversion = '0'\n")
        .write("calc.py", "def add(a, b):\n    return a + b\n")
        .write("test_calc.py", PY_TEST)
        .commit()
    )


def test_python_pass_and_fail(repo: Repo, tmp_path: Path) -> None:
    py = load_profile("python")
    py_repo(repo).write("calc.py", "def add(a, b):\n    return b + a\n")
    report = run_verify(LocalSandbox(SubprocessProc()), repo.root, py, ["calc.py"], "x", env=ENV)
    assert report.passed, report.digest()
    assert [s.status for s in report.steps] == ["pass", "skip", "pass"]  # mypy not configured

    repo.write("calc.py", "import os\n\n\ndef add(a, b):\n    return a - b\n")
    report = run_verify(LocalSandbox(SubprocessProc()), repo.root, py, ["calc.py"], "x", env=ENV)
    d = report.digest()
    assert not report.passed
    assert "calc.py:1:8: F401" in d and "test_calc.py:5: test_add: assert -1 == 3" in d


def test_cli_run_prints_digest_and_exit_code(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", ENV["PATH"])
    py_repo(repo).write("calc.py", "def add(a, b):\n    return a - b\n")
    args = ["run", str(repo.root), "--base", "main", "--state", str(tmp_path / "state")]
    r = CliRunner().invoke(cli, args)
    assert r.exit_code == 1 and "test_calc.py:5" in r.output
    repo.write("calc.py", "def add(a, b):\n    return a + b\n")
    r = CliRunner().invoke(cli, [*args, "--profile", "python"])
    assert r.exit_code == 0 and r.output.startswith("verify passed"), r.output
    repo.write(".factory/protected.yaml", "- test_calc.py\n").commit("protect").write("test_calc.py", "")
    r = CliRunner().invoke(cli, args)
    assert r.exit_code == 1 and "anticheat [blocker]" in r.output


class ScriptedSandbox:
    def __init__(self, results: dict[str, ExecResult]) -> None:
        self.results, self.specs = results, list[ExecSpec]()

    def exec(self, spec: ExecSpec) -> ExecResult:
        self.specs.append(spec)
        key = next((k for k in self.results if (spec.shell or "").startswith(k)), None)
        ok = "--- PASS: TestX (0.00s)\n" if (spec.shell or "").startswith("go test") else ""
        return self.results[key] if key else ExecResult(cmd=[spec.shell or ""], exit_code=0, stdout=ok)


def test_when_skip_timeout_network_and_repo_contract(tmp_path: Path) -> None:
    (tmp_path / "x.go").write_text("")
    sb = ScriptedSandbox(
        {
            "command -v golangci-lint": ExecResult(cmd=[], exit_code=1),
            "go vet": ExecResult(cmd=[], exit_code=124, stdout="slow…", timed_out=True),
        }
    )
    r = run_verify(sb, tmp_path, load_profile("go"), ["x.go"], "sha")
    assert [s.status for s in r.steps] == ["pass", "fail", "skip", "pass"]
    assert "timed out after 300s" in r.digest() and "! lint skipped" in r.digest()
    assert all(s.network == "none" and s.cwd == tmp_path for s in sb.specs)

    (tmp_path / "Makefile").write_text("verify-changed:\n\tgo test ./...\n")
    sb = ScriptedSandbox({})
    r = run_verify(sb, tmp_path, load_profile("go"), ["x.go"], "abc123", network="default")
    assert [s.shell for s in sb.specs] == ["make verify-changed BASE=abc123"] and r.passed
    assert sb.specs[0].network == "default"
