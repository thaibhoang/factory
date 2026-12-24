"""What the web API needs from the service: error kinds, submit once, the spec text (FEAT-002.AC12-AC16)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from factory import events as ev
from factory.human import (
    AlreadyClosed,
    HumanError,
    HumanService,
    KeyConflict,
    NotFound,
    RepoUnreadable,
)
from factory.models import Event, ExecResult, HumanRequest, Job
from factory.services import Services
from factory.system import GitCli, GitError, SubprocessProc
from tests.fakes import FakeGit, FakeProc, make_config, make_services


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., HumanService]]:
    opened: list[Services] = []

    def build(**overrides: Any) -> HumanService:
        cfg = make_config(tmp_path, queue={"kind": "sqlite", "worktrees": False}, plugins=["factory.queue"])
        overrides.setdefault("proc", FakeProc())
        s = make_services(tmp_path, cfg, **overrides)
        opened.append(s)
        return HumanService(cfg, s)

    yield build
    for s in opened:
        s.store.close()


def count(svc: HumanService, table: str) -> int:
    return int(svc.s.store.db.query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])


def ask(svc: HumanService, cause: str = "needs_human", job_id: str = "J1", **data: Any) -> HumanRequest:
    svc.repo.open_from_event(
        Event(
            id=f"E{job_id}",
            ts=svc.s.clock.now(),
            kind=ev.ESCALATED,
            project="demo",
            subject="FEAT-001",
            role="ba",
            job_id=job_id,
            data={"cause": cause, **data},
        )
    )
    (r,) = svc.inbox()
    return r


def test_error_kinds(make: Any) -> None:
    svc = make()
    assert svc.projects() == ["demo"]
    with pytest.raises(NotFound, match="no request"):
        svc.get("nope")
    with pytest.raises(NotFound, match="unknown project 'x'"):
        svc.submit("x", "text")
    with pytest.raises(NotFound, match="unknown project 'x'"):
        svc.submit_once("x", "text", key="k", by="web")
    with pytest.raises(HumanError, match="empty") as bad:
        svc.submit_once("demo", "  ", key="k", by="web")
    assert type(bad.value) is HumanError


@pytest.mark.parametrize("failure", ["exit", "oserror"])
def test_unreadable_repo(make: Any, failure: str) -> None:
    def missing(args: list[str]) -> ExecResult:
        raise FileNotFoundError("no such directory")

    proc = FakeProc()
    if failure == "oserror":
        proc.on(["git"], missing)
    else:
        proc.on(["git"], exit_code=128, stderr="not a git repository")
    with pytest.raises(RepoUnreadable, match="cannot read the branches"):
        make(proc=proc).submit_once("demo", "x", key="k", by="web")


def test_submit_once(make: Any) -> None:
    svc = make()
    fid = svc.submit_once("demo", " Owners log in\n", key="k1", by="web")
    assert svc.submit_once("demo", "Owners log in", key="k1", by="web") == fid
    with pytest.raises(KeyConflict):
        svc.submit_once("demo", "other text", key="k1", by="web")
    assert (count(svc, "features"), count(svc, "queue_jobs"), count(svc, "submit_keys")) == (1, 1, 1)
    assert svc.submit_once("demo", "Owners log in", key="k2", by="web") != fid


def test_a_key_of_another_project_conflicts(make: Any) -> None:
    svc = make()
    svc.submit_once("demo", "x", key="k", by="web")
    svc.cfg.projects["other"] = svc.cfg.projects["demo"]
    with pytest.raises(KeyConflict):
        svc.submit_once("other", "x", key="k", by="web")


def test_a_repeat_survives_a_restart_and_broken_git(make: Any) -> None:
    first = make()
    fid = first.submit_once("demo", "x", key="k", by="web")
    first.s.store.close()
    broken = FakeProc().on(["git"], exit_code=128)
    again = make(proc=broken)
    assert again.submit_once("demo", "x", key="k", by="web") == fid
    assert broken.calls == []


def test_same_key_at_the_same_time(make: Any) -> None:
    both = Barrier(2)

    def git(args: list[str]) -> ExecResult:
        both.wait(10)  # both are past the first lookup
        return ExecResult(cmd=args, exit_code=0)

    svc = make(proc=FakeProc().on(["git"], git))
    with ThreadPoolExecutor(2) as ex:
        ids = list(ex.map(lambda _: svc.submit_once("demo", "x", key="k", by="web"), range(2)))
    assert ids[0] == ids[1]
    assert (count(svc, "features"), count(svc, "queue_jobs")) == (1, 1)


def test_closed_is_reported_before_bad_input(make: Any) -> None:
    svc = make()
    r = ask(svc)
    svc.dismiss(r.id, "by hand", by="thai")
    decisions: list[Callable[[], object]] = [
        lambda: svc.answer(r.id),  # no text
        lambda: svc.answer(r.id, "t", add_budget=-1),
        lambda: svc.approve(r.id),  # not a spec
        lambda: svc.dismiss(r.id),
    ]
    for decide in decisions:
        with pytest.raises(AlreadyClosed, match="already closed") as e:
            decide()
        closed = e.value.request
        assert (closed.state, closed.answer, closed.closed_by) == ("dismissed", "by hand", "thai")


def test_two_decisions_at_once(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = make()
    r = ask(svc)
    both, real_open = Barrier(2), svc._open

    def open_together(ref: str) -> HumanRequest:
        found = real_open(ref)
        both.wait(10)  # both saw it open
        return found

    monkeypatch.setattr(svc, "_open", open_together)

    def decide(text: str) -> Job | AlreadyClosed:
        try:
            return svc.answer(r.id, text, add_budget=1.0)
        except AlreadyClosed as e:
            return e

    with ThreadPoolExecutor(2) as ex:
        results = list(ex.map(decide, ["yes", "no"]))
    (lost,) = [x for x in results if isinstance(x, AlreadyClosed)]
    assert lost.request.state == "answered" and lost.request.answer in ("yes", "no")
    assert (count(svc, "queue_jobs"), count(svc, "budget_grants")) == (1, 1)


def spec_request(svc: HumanService, wt: Path | None) -> HumanRequest:
    payload = {"worktree": str(wt)} if wt else {}
    job = svc.s.queue.enqueue(
        Job(id="J-spec", project="demo", subject="FEAT-001", role="gate_spec", payload=payload)
    )
    return ask(svc, "approve_spec", job_id=job.id)


def test_review_of_a_spec(make: Any, tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "spec.md").write_text("# Spec")
    git = FakeGit(changed={str(wt): ["spec.md", "gone.md"]})
    svc = make(git=git)
    r = spec_request(svc, wt)
    d = svc.details(r.id, with_files=True)
    assert d["review"] == {
        "files": [
            {"path": "spec.md", "text": "# Spec", "reason": None},
            {"path": "gone.md", "text": None, "reason": "missing"},
        ],
        "error": None,
    }
    assert d["to_review"] == [str(wt / "spec.md"), str(wt / "gone.md")]
    assert "review" not in svc.details(r.id)


def test_review_without_a_worktree(make: Any) -> None:
    svc = make()
    r = spec_request(svc, None)
    d = svc.details(r.id, with_files=True)
    assert d["review"]["files"] == [] and "worktree is gone" in d["review"]["error"]
    assert d["to_review"] == []


def test_review_when_git_fails(make: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class BrokenGit(FakeGit):
        calls = 0

        def changed_files(self, cwd: Path, base: str) -> list[str]:
            self.calls += 1
            raise GitError("boom at /secret")

    git = BrokenGit()
    svc = make(git=git)
    r = spec_request(svc, tmp_path)
    d = svc.details(r.id, with_files=True)
    assert git.calls == 1
    assert d["review"]["files"] == [] and "/secret" not in d["review"]["error"]
    assert d["to_review"] == ["(git: boom at /secret)"] and "boom" in caplog.text


def test_other_requests_have_no_review(make: Any) -> None:
    svc = make()
    r = ask(svc)
    assert svc.details(r.id, with_files=True)["review"] is None


def test_review_with_real_git(make: Any, tmp_path: Path) -> None:
    wt = tmp_path / "real"
    wt.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=wt, check=True)

    git("init", "-q", "-b", "main")
    (wt / "old.md").write_text("old")
    git("add", "-A")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "ctx/FEAT-001")
    (wt / "old.md").unlink()
    (wt / "committed.md").write_text("done")
    git("add", "-A")
    git("commit", "-qm", "spec")
    (wt / "đặc tả.md").write_text("Nội dung", encoding="utf-8")
    (tmp_path / "secret").write_text("secret")
    (wt / "link.md").symlink_to(tmp_path / "secret")
    proc = SubprocessProc()
    svc = make(proc=proc, git=GitCli(proc))
    r = spec_request(svc, wt)
    review = svc.details(r.id, with_files=True)["review"]
    assert review["error"] is None
    assert {f["path"]: (f["text"], f["reason"]) for f in review["files"]} == {
        "committed.md": ("done", None),
        "old.md": (None, "missing"),
        "link.md": (None, "outside"),
        "đặc tả.md": ("Nội dung", None),
    }


def test_a_refused_decision_leaves_the_request_open(make: Any) -> None:
    svc = make()
    r = ask(svc)
    refused: list[Callable[[], object]] = [
        lambda: svc.answer(r.id, "  "),
        lambda: svc.answer(r.id, "t", add_budget=0),
        lambda: svc.answer(r.id, "t", add_budget=float("nan")),
        lambda: svc.approve(r.id),
    ]
    for decide in refused:
        with pytest.raises(HumanError) as e:
            decide()
        assert type(e.value) is HumanError
    assert svc.get(r.id).state == "open"
    assert (count(svc, "queue_jobs"), count(svc, "budget_grants")) == (0, 0)


@pytest.mark.parametrize("first", ["approve", "dismiss", "answer"])
def test_a_different_second_decision_changes_nothing(make: Any, first: str) -> None:
    svc = make()
    r = spec_request(svc, None)
    decide: dict[str, Callable[[], object]] = {
        "approve": lambda: svc.approve(r.id),
        "dismiss": lambda: svc.dismiss(r.id),
        "answer": lambda: svc.answer(r.id, "change it"),
    }
    decide[first]()
    before = (svc.get(r.id), count(svc, "queue_jobs"))
    for again in decide.values():
        with pytest.raises(AlreadyClosed):
            again()
    assert (svc.get(r.id), count(svc, "queue_jobs")) == before
