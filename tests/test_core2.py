"""Core-2: additive requests from the block groups (payload carry, labels, acs, CLI loader, report, git)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from factory import cli as cli_mod
from factory.config import load_for_cli, set_cli_config_path
from factory.orchestrator import ESCALATION_CAUSES, Orchestrator
from factory.runners.fake import FakeRunner
from factory.system import GitCli, GitError, SubprocessProc
from tests.fakes import FakeGit, make_config, make_services
from tests.helpers import ho, stage_job

T1 = "T-012-01"
V = {"cmd": "go test ./...", "result": "pass"}


def _orch(tmp_path: Path) -> Orchestrator:
    cfg = make_config(tmp_path)
    return Orchestrator(cfg, make_services(tmp_path, cfg))


def _r(o: Orchestrator) -> FakeRunner:
    assert isinstance(o.s.runner, FakeRunner)
    return o.s.runner


def test_payload_carry_and_labels(tmp_path: Path) -> None:
    o = _orch(tmp_path)
    _r(o).add("dev", ho(T1, "dev", "gate_code", "ready_for_review", verify=V), subject=T1)
    payload = {
        "protected": ["migrations/**"],
        "allow_config": True,
        "labels": {"feature": "FEAT-012", "n": 3},
    }
    res = o.run_stage(stage_job(T1, "dev", **payload))
    [nxt] = [j for j in o.s.queue.jobs() if j.id in res.enqueued]  # type: ignore[attr-defined]
    assert nxt.payload["protected"] == ["migrations/**"] and nxt.payload["allow_config"] is True
    assert nxt.payload["labels"] == {"feature": "FEAT-012", "n": 3}
    [run] = o.s.store.runs.list()
    assert json.loads(run["labels"]) == {"feature": "FEAT-012", "n": "3", "job_id": f"J-dev-{T1}"}


@pytest.mark.parametrize("payload,want", [({"acs": ["FEAT-012.AC1", "FEAT-012.AC2"]}, 2), ({}, None)])
def test_task_done_carries_acs_count(tmp_path: Path, payload: dict[str, object], want: int | None) -> None:
    o = _orch(tmp_path)
    _r(o).add("qa", ho(T1, "qa", "pm", "done", verify=V), subject=T1)
    o.run_stage(stage_job(T1, "qa", **payload))
    [e] = o.s.store.events.list(kind="task.done")
    assert e.data["acs"] == want


def test_load_for_cli_uses_global_option_and_exits_2(tmp_path: Path) -> None:
    path = tmp_path / "factory.yaml"
    path.write_text("state_dir: ./s\n")
    set_cli_config_path(str(path))
    try:
        assert load_for_cli().state_dir == (tmp_path / "s").resolve()
        set_cli_config_path(str(tmp_path / "missing.yaml"))
        with pytest.raises(typer.Exit) as ex:
            load_for_cli()
        assert ex.value.exit_code == 2
    finally:
        set_cli_config_path(None)


def test_report_delegates_to_trace_plugin(tmp_path: Path) -> None:
    runner = CliRunner()
    plain = tmp_path / "plain.yaml"
    plain.write_text("state_dir: ./s\n")
    r = runner.invoke(cli_mod.app, ["--config", str(plain), "report"])
    assert r.exit_code == 2 and "needs the trace plugin" in r.output
    traced = tmp_path / "traced.yaml"
    traced.write_text("state_dir: ./s\nplugins: [tests.trace_stub_plugin]\n")
    r = runner.invoke(cli_mod.app, ["--config", str(traced), "report", "--json"])
    assert r.exit_code == 0, r.output
    assert "trace report json=True state=s" in r.output
    set_cli_config_path(None)


def test_merge_is_an_escalation_cause() -> None:
    assert "merge" in ESCALATION_CAUSES


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_gitcli_attach_and_merge_abort(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("base\n")
    g = GitCli(SubprocessProc())
    g.commit_all(repo, "init")
    _git(repo, "branch", "task")
    wt = tmp_path / "wt"
    g.worktree_attach(repo, wt, "task")  # existing branch, no -b
    assert g.current_branch(wt) == "task"
    (wt / "a.txt").write_text("task side\n")
    g.commit_all(wt, "task change")
    (repo / "a.txt").write_text("main side\n")
    g.commit_all(repo, "main change")
    with pytest.raises(GitError):
        g.merge_no_ff(repo, "task", "merge task")
    g.merge_abort(repo)
    assert (repo / "a.txt").read_text() == "main side\n"
    assert not (repo / ".git" / "MERGE_HEAD").exists()


def test_fakegit_attach_conflict_abort(tmp_path: Path) -> None:
    fg = FakeGit(conflicts={"task"})
    fg.worktree_attach(tmp_path, tmp_path / "wt", "task")
    assert fg.worktrees == [(tmp_path / "wt", "task", "task")] and (tmp_path / "wt").is_dir()
    with pytest.raises(GitError):
        fg.merge_no_ff(tmp_path, "task", "m")
    fg.merge_abort(tmp_path)
    assert fg.aborts == [tmp_path]
    assert fg.merge_no_ff(tmp_path, "other", "m")
