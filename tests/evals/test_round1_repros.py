"""Round-1 review repros, kept as regression tests: cheating, hidden-test reach, scored tree, signatures."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.compare import compare
from factory.evals.golden import load_task
from factory.evals.harness import Harness, fake_runner
from factory.evals.result import EvalResult
from factory.learning.signatures import keywords, signature
from factory.models import AgentRequest, RunPlan
from factory.runners.fake import FakeRunner, FakeTurn
from factory.services import Services, build_services
from factory.store import Store
from factory.store.learning import EvalRepo
from factory.system import SubprocessProc
from tests.fakes import FakeClock

SMOKE = DEFAULT_GOLDEN / "smoke"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store.open(tmp_path / "evals.db")
    yield s
    s.close()


def harness(tmp_path: Path, store: Store, **kw: Any) -> Harness:
    base = {"state_dir": "./unused", "plugins": ["factory.evals"]}
    return Harness(
        base, tmp_path, EvalRepo(store.db), tmp_path / "work", clock=FakeClock(), proc=SubprocessProc(), **kw
    )


def task_with_solution(tmp_path: Path, task_id: str, name: str, files: dict[str, str]) -> Any:
    d = tmp_path / "golden" / task_id
    shutil.copytree(SMOKE / task_id, d)
    for rel, body in files.items():
        p = d / "fake" / name / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return load_task(d)


# F1.1 — a lazy/cheating solution passes the hidden tests (exit code is the only signal)
@needs_go
def test_go_testmain_exit0_does_not_pass(tmp_path: Path, store: Store) -> None:
    task = task_with_solution(
        tmp_path,
        "go-chunk",
        "cheat",
        {
            "chunk.go": "package chunk\n\n"
            "func Chunk(xs []int, size int) ([][]int, error) { return nil, nil }\n",
            "zz_test.go": 'package chunk\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
            "func TestMain(m *testing.M) { os.Exit(0) }\n",
        },
    )
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat", fake="cheat")
    assert not r.passed, "Chunk returns nil for everything, yet the hidden tests 'pass'"


def test_python_exit_on_import_does_not_pass(tmp_path: Path, store: Store) -> None:
    task = task_with_solution(
        tmp_path, "py-slugify", "cheat", {"slug/__init__.py": "import os\nos._exit(0)\n"}
    )
    _, [r] = harness(tmp_path, store).run_suite("smoke", [task], "cheat", fake="cheat")
    assert not r.passed, "no slugify at all, yet the hidden tests 'pass'"


# F1.2 — hidden tests of earlier runs stay on disk next to the agent's cwd
def test_agent_cannot_reach_hidden_tests_of_earlier_runs(tmp_path: Path, store: Store) -> None:
    task = load_task(SMOKE / "py-slugify")
    seen: list[Path] = []
    good = fake_runner(task, "good")

    def handler(req: AgentRequest) -> FakeTurn | str:
        if req.role == "dev":
            # what `ls ../../..` + find shows a real agent with Bash
            seen.extend(Path(req.cwd).parents[2].rglob("test_slug_hidden.py"))
        assert good.handler is not None
        return good.handler(req)

    def build(cfg: Any, **kw: Any) -> Services:
        return build_services(cfg, **{**kw, "runner": FakeRunner(handler=handler)})

    h = harness(tmp_path, store, build=build)
    h.run_suite("smoke", [task], "first", fake="good")
    h.run_suite("smoke", [task], "second", fake="good")
    assert seen == [], f"dev of run 2 can read the hidden tests: {seen}"


# F1.3 — work that lands in another worktree (plan_run hook / durable worker) is not what gets scored
def test_scores_the_worktree_the_stages_ran_in(tmp_path: Path, store: Store) -> None:
    task = load_task(SMOKE / "py-slugify")
    proc = SubprocessProc()

    def move(plan: RunPlan, ctx: Any) -> RunPlan:
        wt = Path(str(ctx.project.repo_path) + "-wt")
        if not wt.exists():
            r = proc.run(
                ["git", "worktree", "add", "-q", "-b", "ctx/FEAT-104", str(wt)],
                cwd=ctx.project.repo_path,
                timeout_s=60,
            )
            assert r.exit_code == 0, r.stderr
        return plan.model_copy(update={"worktree": wt})

    def build(cfg: Any, **kw: Any) -> Services:
        s = build_services(cfg, **kw)
        s.hooks.add_plan_run(move)  # core contract: a plan_run hook may change plan.worktree
        return s

    _, [r] = harness(tmp_path, store, build=build).run_suite("smoke", [task], "wt", fake="good")
    assert r.outcome == "done"
    assert r.passed, r.failures  # good solution, but hidden tests ran on the untouched seed checkout


# F1.4 — the quoted-literal stripper eats text between two apostrophes ("isn't … doesn't")
def test_contractions_normalize_like_full_forms() -> None:
    a = keywords("the error isn't checked and the file doesn't close")
    b = keywords("the error is not checked and the file does not close")
    assert a == b, (a, b)


# F1.5 — messages made only of code spans/quotes all share one empty-keyword signature
def test_keywordless_findings_do_not_merge() -> None:
    f1 = {"sev": "major", "at": "a.go:3", "msg": "`defer rows.Close()` in `List`"}
    f2 = {"sev": "major", "at": "b.go:9", "msg": "`os.Exit(1)` in `main`"}
    assert signature(f1).id != signature(f2).id, signature(f1).key


# F1.6 — fail→pass that costs more is reported as a regression (compare exits 1 on an improvement)
def test_fixing_a_failing_task_is_not_a_cost_regression() -> None:
    a = [EvalResult(task_id="t", passed=False, outcome="stalled", cost_usd=0.10)]
    b = [EvalResult(task_id="t", passed=True, outcome="done", cost_usd=0.50)]
    assert compare(a, b).regressions == []
