"""Seams between blocks that only meet in a full config (regressions found by the integration build)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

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


def test_evals_absolute_golden_dir_allowed_other_absolute_paths_exit_2(tmp_path: Path) -> None:
    import subprocess
    import sys

    import yaml

    from factory.config import ConfigError
    from factory.evals.harness import check_isolated

    golden = Path(__file__).resolve().parents[2] / "golden"
    check_isolated({"evals": {"golden_dir": str(golden)}})  # a read-only input: fine
    with pytest.raises(ConfigError):
        check_isolated({"learning": {"proposals_dir": "/srv/proposals"}})
    doc = {
        "state_dir": "./state",
        "runner": {"kind": "fake"},
        "projects": {},
        "plugins": ["factory.evals", "factory.learning"],
        "evals": {"golden_dir": str(golden)},
        "learning": {"proposals_dir": str(tmp_path / "p")},
    }
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(yaml.safe_dump(doc))
    args = ["--config", str(cfg), "evals", "run", "--suite", "smoke", "--variant", "v", "--fake"]
    res = subprocess.run([sys.executable, "-m", "factory.cli", *args], capture_output=True, text=True,
                         cwd=tmp_path, timeout=120)  # fmt: skip
    assert res.returncode == 2, res.stderr
    assert "proposals_dir" in res.stderr and "Traceback" not in res.stderr, res.stderr


def test_example_config_loads_as_shipped_with_every_block(tmp_path: Path) -> None:
    from factory.config import load_config
    from factory.queue.sqlite import SqliteQueue
    from factory.queue.worker import DurableWorker
    from factory.sandbox.docker import DockerSandbox

    text = (Path(__file__).resolve().parents[2] / "factory.example.yaml").read_text(encoding="utf-8")
    (tmp_path / "factory.yaml").write_text(text)
    cfg = load_config(tmp_path / "factory.yaml")
    assert [p.rsplit(".", 1)[1] for p in cfg.plugins] == [
        "verify", "cost", "trace", "sandbox", "queue", "evals", "learning"
    ]  # fmt: skip
    s = make_services(tmp_path, cfg)
    assert isinstance(s.queue, SqliteQueue) and isinstance(s.worker, DurableWorker)
    assert isinstance(s.sandbox, DockerSandbox)
    s.store.close()


class Recorder:
    def __init__(self) -> None:
        self.seen: list[Any] = []

    def exec(self, spec: Any) -> Any:
        from factory.models import ExecResult

        self.seen.append(spec)
        return ExecResult(cmd=[], exit_code=0)


def test_project_stack_picks_the_docker_image_over_marker_files(tmp_path: Path) -> None:
    from factory.models import ExecSpec
    from factory.sandbox.docker import DockerSandbox, SandboxConfig
    from factory.system import StackSandbox, with_stack

    (tmp_path / "go.mod").write_text("module x\n")  # tooling marker of another stack
    sb = DockerSandbox(SubprocessProc(), SandboxConfig(kind="docker"))
    argv = lambda spec: sb.command(spec, "n")[0]  # noqa: E731
    plain = ExecSpec(argv=("true",), cwd=tmp_path)
    assert "factory-go:latest" in argv(plain)  # detection is the fallback
    for stack, img in (("python", "factory-python:latest"), ("ts", "factory-node:latest"),
                       ("rails", "factory-ruby:latest"),
                       ("python-ts", "factory-python-ts:latest"),
                       ("finamate", "factory-finamate:latest")):  # fmt: skip
        rec = Recorder()
        StackSandbox(rec, stack).exec(plain)
        assert rec.seen[0].image == stack and img in argv(rec.seen[0])
    assert with_stack(LocalSandbox(SubprocessProc()), "go").__class__ is LocalSandbox
    rec = Recorder()
    StackSandbox(rec, "go").exec(plain.model_copy(update={"image": "python"}))
    assert rec.seen[0].image == "python"  # an explicit image wins


def test_verify_runs_checks_in_the_project_stack(tmp_path: Path) -> None:
    import shutil
    import subprocess

    from factory.models import ExecResult, ExecSpec, ProjectRef
    from factory.verify import merge_verifier

    if shutil.which("go") is None:
        pytest.skip("needs go")
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "go.mod").write_text("module x\n\ngo 1.21\n")
    (repo / "x.go").write_text("package x\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@x"]
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "b"]):
        subprocess.run([*git, *cmd], cwd=repo, check=True, capture_output=True)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout
    base = base.strip()
    proc = SubprocessProc()
    images: list[str | None] = []

    class Rec:  # an isolating sandbox (not LocalSandbox) that runs locally
        def exec(self, spec: ExecSpec) -> ExecResult:
            images.append(spec.image)
            return LocalSandbox(proc).exec(spec)

    cfg = make_config(tmp_path, plugins=["factory.verify"])
    verify = merge_verifier(cfg, Rec(), proc)
    verify(ProjectRef(name="demo", repo_path=repo, stack="go"), repo, base)
    assert images and set(images) == {"go"}, images


def test_doctor_checks_the_factory_git_identity(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from factory.cli import app

    cfg = tmp_path / "factory.yaml"
    cfg.write_text(f"state_dir: {tmp_path / 'state'}\nprojects: {{}}\nrunner: {{kind: fake}}\n"
                   "git: {author_name: bot, author_email: bot@example.com}\n")  # fmt: skip
    res = CliRunner().invoke(app, ["--config", str(cfg), "doctor"])
    assert "[ok] git identity: bot <bot@example.com>" in res.output, res.output
    cfg.write_text(cfg.read_text().replace("bot@example.com", "nobody"))
    res = CliRunner().invoke(app, ["--config", str(cfg), "doctor"])
    assert "[FAIL] git identity" in res.output and res.exit_code == 1, res.output
