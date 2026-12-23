"""Core-2: additive requests from the block groups (payload carry, labels, acs, CLI loader, report, git)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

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
    assert nxt.payload["labels"] == {"feature": "FEAT-012", "n": "3"}  # normalized to strings (core-3)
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
    traced = tmp_path / "traced.yaml"
    traced.write_text("state_dir: ./s\nplugins: [tests.trace_stub_plugin]\n")
    try:
        r = runner.invoke(cli_mod.app, ["--config", str(plain), "report"])
        assert r.exit_code == 2 and "needs the trace plugin" in r.output
        r = runner.invoke(cli_mod.app, ["--config", str(traced), "report", "--json"])
        assert r.exit_code == 0, r.output
        assert "trace report json=True state=s" in r.output
        r = runner.invoke(cli_mod.app, ["--config", str(traced), "report", "--by", "nope"])  # F1.1
        assert r.exit_code == 2 and "--by must be one of" in r.output
    finally:
        set_cli_config_path(None)


def test_legacy_cfg_honours_patched_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocks that patch `cli._state["config"]` (before load_for_cli existed) keep working."""
    path = tmp_path / "factory.yaml"
    path.write_text("state_dir: ./legacy\n")
    monkeypatch.setitem(cli_mod._state, "config", str(path))
    assert cli_mod._cfg().state_dir.name == "legacy"


class _MetaContext:
    """Wraps a real context; task cards carry acs and labels."""

    def __init__(self, inner: Any, meta: dict[str, dict[str, Any]]) -> None:
        self.inner, self.meta = inner, meta

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def task_meta(self, project: Any, worktree: Any, task: str) -> dict[str, Any]:
        return self.meta.get(task, {})


def _meta_orch(tmp_path: Path, meta: dict[str, dict[str, Any]]) -> Orchestrator:
    cfg = make_config(tmp_path)
    base = make_services(tmp_path, cfg)
    return Orchestrator(
        cfg, make_services(tmp_path, cfg, store=base.store, context=_MetaContext(base.context, meta))
    )


def test_task_done_acs_from_task_card(tmp_path: Path) -> None:
    o = _meta_orch(tmp_path, {T1: {"acs": ["A", "B", "C"]}})
    _r(o).add("qa", ho(T1, "qa", "pm", "done", verify=V), subject=T1)
    o.run_stage(stage_job(T1, "qa"))
    [e] = o.s.store.events.list(kind="task.done")
    assert e.data["acs"] == 3


def test_fan_out_merges_task_card_labels(tmp_path: Path) -> None:
    F, T2 = "FEAT-012", "T-012-02"
    o = _meta_orch(tmp_path, {T1: {"labels": {"size": "trivial"}}})
    r = _r(o)
    r.add("tech", ho(F, "tech", "gate_plan", "needs_review", refs=[T1, T2]), subject=F)
    r.add("gate_plan", ho(F, "gate_plan", "dev", "approved"), subject=F)
    o.run_stage(stage_job(F, "tech", labels={"team": "a"}))
    res = o.run_stage(stage_job(F, "gate_plan", labels={"team": "a"}))
    jobs = {j.subject: j for j in o.s.queue.jobs() if j.id in res.enqueued}  # type: ignore[attr-defined]
    assert jobs[T1].payload["labels"] == {"team": "a", "size": "trivial"}
    assert jobs[T2].payload["labels"] == {"team": "a"}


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


def test_pm_ready_for_dev_on_a_feature_fans_out_its_new_tasks(tmp_path: Path) -> None:
    """pm at the join adds a follow-up task and sends the feature to dev: the task goes out."""
    F, T3 = "FEAT-012", "T-012-03"
    o = _meta_orch(tmp_path, {})
    _r(o).add("pm", ho(F, "pm", "dev", "ready_for_dev", refs=[T3]), subject=F)
    res = o.run_stage(stage_job(F, "pm"))
    jobs = [j for j in o.s.queue.jobs() if j.id in res.enqueued]  # type: ignore[attr-defined]
    assert [(j.subject, j.role) for j in jobs] == [(T3, "dev")]
