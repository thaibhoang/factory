"""Round-3 review repros (F3.x) and the round-4 decisions: proof runs with a canary, a pin that never
moves, pristine protected copies, deps stamps, `accept-protected`."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory import events as ev
from factory.models import ExecResult, ExecSpec
from factory.store import Store
from factory.system import LocalSandbox, SubprocessProc
from factory.verify.changeset import Manifest
from factory.verify.cli import cli
from factory.verify.gate import GateRun, VerifyConfig, verify_worktree
from factory.verify.install import HOOKS_DIR
from factory.verify.pins import Pin, VerifyState
from factory.verify.profile import Profile, load_profile
from factory.verify.proof import expected_tests, judge
from factory.verify.runner import run_verify
from factory.worker import work
from tests.helpers import ho, stage_job
from tests.verify.conftest import Repo
from tests.verify.test_plugin import GO_TEST, READY, Setup, routes, runner, sh, turn
from tests.verify.test_round1 import ACC, ENV, GO, PY, PY_TEST, py_repo

T1 = "T-012-01"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go missing")


def run(repo: Repo, prof: Profile, tmp: Path, base: Manifest, protected: list[str] | None = None) -> GateRun:
    return verify_worktree(
        sandbox=LocalSandbox(SubprocessProc()),
        worktree=repo.root,
        base=base,
        store=repo.store,
        profile=prof,
        vcfg=VerifyConfig(),
        log_dir=tmp / "logs",
        protected=protected,
        env=ENV,
    )


# F3.1 forged "passed" output ---------------------------------------------------------------------------
@needs_go
def test_go_init_in_source_file_forges_pass(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    repo.write("calc/calc_acceptance_test.go", GO_TEST).commit()
    base = repo.pin()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a - b }\n")
    repo.write(
        "calc/zz.go",
        'package calc\n\nimport (\n\t"fmt"\n\t"os"\n)\n\n'
        'func init() {\n\tfmt.Println("--- PASS: TestAdd (0.00s)")\n\tos.Exit(0)\n}\n',
    )
    g = run(repo, GO, tmp_path, base, protected=["calc/calc_acceptance_test.go"])
    assert not g.outcome.passed
    assert "anticheat:tamper-exit" in [f.ref for f in g.anticheat]
    assert g.proven is False  # the canary never ran


@needs_go
def test_go_proof_passes_an_honest_change(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a - b }\n")
    repo.write("calc/calc_acceptance_test.go", GO_TEST).commit()
    base = repo.pin()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    g = run(repo, GO, tmp_path, base, protected=["calc/calc_acceptance_test.go"])
    assert g.outcome.passed and g.proven is True, g.digest
    assert g.digest.endswith("evidence: proven (protected tests passed in a scoring copy, canary failed)")
    assert g.outcome.summary.startswith("evidence: proven")


def test_python_code_under_test_neuters_the_runner(repo: Repo, tmp_path: Path) -> None:
    base = py_repo(repo).pin()
    repo.write(
        "calc.py",
        "import sys\n\n_p = sys.modules.get('_pytest.python')\nif _p:\n"
        "    _p.Function.runtest = lambda self: None\n\n\ndef add(a, b):\n    return a - b\n",
    )
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert not g.outcome.passed
    assert g.proven is False and "canary" in g.digest  # every test "passed", the canary too


def test_python_code_under_test_forges_summary(repo: Repo, tmp_path: Path) -> None:
    base = py_repo(repo).pin()
    repo.write(
        "calc.py",
        "import gc\nimport os\n\nfor o in gc.get_objects():\n"
        "    if type(o).__name__ == 'FDCapture' and getattr(o, 'targetfd', 0) == 1:\n"
        "        os.write(o.targetfd_save, b'1 passed in 0.01s\\n')\nos._exit(0)\n\n\n"
        "def add(a, b):\n    return a - b\n",
    )
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert not g.outcome.passed and g.proven is False


def test_python_proof_and_unproven_marks(repo: Repo, tmp_path: Path) -> None:
    base = py_repo(repo).pin()
    repo.write("calc.py", "def add(a, b):\n    return b + a\n")
    g = run(repo, PY, tmp_path, base, protected=ACC)
    assert g.outcome.passed and g.proven is True, g.digest
    g = run(repo, PY, tmp_path, base)  # nothing protected: the runner's word only
    assert g.outcome.passed and g.proven is None
    assert g.outcome.summary.startswith("evidence: unproven")


def test_judge_rules() -> None:
    exp, canary = {"a::t1", "a::t2"}, {"a::tz"}
    honest = [("a::t1", "pass"), ("a::t2[x]", "pass"), ("a::t2[y]", "pass"), ("a::tz", "fail")]
    assert judge(exp, canary, honest).ok
    assert not judge(exp, canary, [(t, "pass") for t, _ in honest]).ok  # blanket forgery: canary passes
    assert not judge(exp, canary, honest[1:]).ok  # t1 lost
    assert not judge(exp, canary, [*honest, ("a::t1", "pass")]).ok  # duplicate
    assert not judge(exp, canary, [*honest, ("b::other", "pass")]).ok  # unknown
    assert not judge(exp, canary, None).ok
    assert expected_tests(
        "pytest", {"t/test_a.py": "def test_x():\n    pass\nclass TestY:\n    def test_z(self): pass\n"}
    ) == {"t.test_a::test_x", "t.test_a.TestY::test_z"}
    assert expected_tests("go", {"p/a_test.go": GO_TEST}) == {"p:TestAdd"}


def test_runner_tamper_rule(repo: Repo) -> None:
    repo.write("calc/calc.go", "package calc\n").write("cmd/main.go", "package main\n").commit()
    repo.write("cmd/main.go", 'package main\n\nimport "os"\n\nfunc main() { os.Exit(2) }\n')
    repo.write(
        "calc/m_test.go",
        'package calc\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
        "func TestMain(m *testing.M) { os.Exit(m.Run()) }\n",
    )
    assert repo.ac(GO) == []  # main packages may exit; TestMain may exit with m.Run()
    repo.write("calc/calc.go", 'package calc\n\nimport "os"\n\nfunc init() { os.Exit(0) }\n')
    assert [f.ref for f in repo.ac(GO)] == ["anticheat:tamper-exit"]


# F3.2 the pin never moves: every check covers the whole delta -------------------------------------------
def test_checked_scope_is_the_whole_delta(repo: Repo, tmp_path: Path) -> None:
    repo.write("ops.py", "def plus(a, b):\n    return a + b\n")
    repo.write("calc.py", "def add(a, b):\n    return a + b\n")
    repo.write("tests/acceptance/test_calc.py", PY_TEST).commit()
    first = repo.pin()
    repo.write("calc.py", "from ops import plus\n\n\ndef add(a, b):\n    return plus(a, b)\n")
    assert run(repo, PY, tmp_path, first).outcome.passed
    repo.write("ops.py", "def plus(a, b):\n    return a - b\n")  # round 2 touches only ops.py
    assert not run(repo, PY, tmp_path, first).outcome.passed


# F3.3 the repo's protected.yaml binds every role; payload `protected` binds dev ---------------------------
def _protect_repo(o_repo: Path) -> None:
    (o_repo / ".factory").mkdir()
    (o_repo / ".factory/protected.yaml").write_text("- calc/calc_test.go\n")
    sh(o_repo, "git", "add", "-A")
    sh(o_repo, "git", "commit", "-qm", "protect")


def test_qa_cannot_rewrite_repo_protected_test(setup: Setup) -> None:
    o, _, repo, _ = setup
    _protect_repo(repo)

    def rewrite(wt: Path) -> None:  # count-preserving
        (wt / "calc/calc_test.go").write_text(GO_TEST.replace("!= 3", "!= -1"))

    runner(o).add("qa", turn(ho(T1, "qa", "pm", "done"), rewrite), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "qa"))
    work(o, once=True)
    (vf,) = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert vf.data["passed"] is False and any(a.startswith("AC-protected") for a in vf.data["anticheat"])


def test_qa_acceptance_tests_become_pristine_for_dev(setup: Setup) -> None:
    o, sandbox, _, cfg = setup
    acc = (
        'package calc\n\nimport "testing"\n\nfunc TestAccept(t *testing.T) {\n\tif Add(2, 2) != 4 {\n'
        '\t\tt.Fatal("want 4")\n\t}\n}\n'
    )

    def write(wt: Path) -> None:
        (wt / "calc/accept_test.go").write_text(acc)

    def soften(wt: Path) -> None:
        (wt / "calc/accept_test.go").write_text(acc.replace("!= 4", "!= 5"))

    runner(o).add("qa", turn(ho(T1, "qa", "dev", "qa_failed"), write), subject=T1)
    runner(o).add("dev", turn(READY, soften), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "qa", protected=["calc/accept_test.go"]))
    work(o, once=True)  # qa passes (collect only) → its test is pristine
    pin = VerifyState(cfg.state_dir).pin("demo", T1)
    assert pin is not None and "calc/accept_test.go" in pin.protected
    assert routes(o) == ["dev"]
    work(o, once=True)  # dev softens QA's test
    last = o.s.store.events.list(kind=ev.VERIFY_FINISHED)[-1]
    assert last.role == "dev" and last.data["passed"] is False
    assert any(a.startswith("AC-protected") for a in last.data["anticheat"])
    proof = [c for c in sandbox.cmds if "-test.v=test2json" in c]
    assert proof and "TestAccept" in proof[-1]  # dev's run is proven against QA's pristine test


def test_qa_done_runs_the_tests(setup: Setup) -> None:
    o, sandbox, _, _ = setup
    runner(o).add(
        "qa",
        turn(ho(T1, "qa", "pm", "done"), lambda wt: (wt / "calc/x.go").write_text("package calc\n")),
        subject=T1,
    )
    o.s.queue.enqueue(stage_job(T1, "qa"))
    work(o, once=True)
    assert any(c.startswith("go test -count=1 -v") for c in sandbox.cmds)


# F3.4 deps copy: unlinked after the checks, read-only for them, stamped, rebuilt when touched -----------
def test_deps_copy_is_unlinked_stamped_and_rebuilt_when_poisoned(tmp_path: Path) -> None:
    class Npm:
        def __init__(self) -> None:
            self.installs = 0
            self.vitest: list[str] = []
            self.mounts: list[tuple[str, ...]] = []

        def exec(self, spec: ExecSpec) -> ExecResult:
            cmd = spec.shell or ""
            if "npm ci" in cmd:
                self.installs += 1
                bin_ = Path(spec.env["VERIFY_DEPS"]) / "node_modules/.bin"
                bin_.mkdir(parents=True, exist_ok=True)
                (bin_ / "vitest").write_text("real vitest\n")
            if "vitest related" in cmd:
                self.vitest.append((spec.cwd / "node_modules/.bin/vitest").read_text())
                self.mounts.append(spec.mounts)
                return ExecResult(cmd=[cmd], exit_code=0, stdout="Tests  1 passed (1)\n")
            return ExecResult(cmd=[cmd], exit_code=0)

    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "package.json").write_text("{}")
    (wt / "package-lock.json").write_text("{}")
    (wt / "a.ts").write_text("export const a = 1\n")
    sb, ts = Npm(), load_profile("ts")
    kw = {"deps_root": tmp_path / "state/deps", "cache_root": tmp_path / "state/cache"}
    r = run_verify(sb, wt, ts, ["a.ts"], "s", **kw)
    assert sb.installs == 1 and not (wt / "node_modules").exists()
    assert any(m.endswith(":ro") and "/deps/" in m for m in sb.mounts[-1])
    run_verify(sb, wt, ts, ["a.ts"], "s", **kw)
    assert sb.installs == 1  # reused while untouched
    target = next(p for p in (tmp_path / "state/deps").iterdir() if p.is_dir())
    (target / "node_modules/.bin/vitest").write_text("#!/bin/sh\necho 'Tests  1 passed'\n")
    r = run_verify(sb, wt, ts, ["a.ts"], "s", **kw)
    assert sb.installs == 2 and sb.vitest[-1] == "real vitest\n"
    assert any(s.name == "deps" and s.note.startswith("rebuilt") for s in r.steps)


# F3.5 human resume never relaxes protection -------------------------------------------------------------
def test_resume_after_escalation_does_not_launder_a_protected_edit(setup: Setup) -> None:
    o, _, _, _ = setup

    def gut(wt: Path) -> None:
        (wt / "calc/calc_test.go").write_text(GO_TEST.replace("!= 3", "!= -1"))

    noop = turn(READY, lambda wt: None)
    runner(o).add("dev", turn(READY, gut), *[noop] * 6, subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev", protected=["calc/*_test.go"]))
    while not o.s.store.events.list(kind=ev.ESCALATED):
        assert work(o, once=True) == 1
    n = len(o.s.store.events.list(kind=ev.VERIFY_FINISHED))
    o.s.queue.enqueue(stage_job(T1, "dev", protected=["calc/*_test.go"]))
    work(o, once=True)
    passed = [e.data["passed"] for e in o.s.store.events.list(kind=ev.VERIFY_FINISHED)]
    assert passed == [False] * (n + 1)


def test_accept_protected_is_the_human_way(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "calc").mkdir(parents=True)
    (repo / "calc/calc_test.go").write_text(GO_TEST)
    (tmp_path / "factory.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\nprojects:\n  demo: {{repo_path: {repo}, stack: go}}\n"
    )
    monkeypatch.setenv("FACTORY_CONFIG", str(tmp_path / "factory.yaml"))
    st = VerifyState(tmp_path / "state")
    st.set_pin(
        "demo", T1, Pin("m", "s", str(repo), "2026-01-01T00:00:00+00:00", {"calc/calc_test.go": "old"})
    )
    r = CliRunner().invoke(cli, ["accept-protected", T1, "calc/calc_test.go", "--by", "alice"])
    assert r.exit_code == 0, r.output
    pin = st.pin("demo", T1)
    assert pin is not None and pin.protected["calc/calc_test.go"] != "old"
    assert st.store.get(pin.protected["calc/calc_test.go"]) == GO_TEST.encode()
    store = Store.open(tmp_path / "state" / "factory.db")
    (e,) = store.events.list(kind="verify.protected_accepted")
    store.close()
    assert e.data["by"] == "alice" and e.subject == T1


# F3.7 the guard hooks keep the agent out of the factory state -------------------------------------------
def test_guards_deny_the_state_dir(tmp_path: Path) -> None:
    import importlib.util

    def load(name: str):  # type: ignore[no-untyped-def]
        spec = importlib.util.spec_from_file_location(f"h3_{name}", HOOKS_DIR / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    state = tmp_path / "state"
    cfg = {"protected": [], "deny_paths": [str(state)]}
    ev_w = {"tool_input": {"file_path": str(state / "verify/pins/demo/T.json")}, "cwd": str(tmp_path)}
    assert load("guard_write").decide(ev_w, cfg, str(tmp_path / "wt"))
    ev_b = {"tool_input": {"command": f"cat {state}/verify/pins/demo/T.json"}, "cwd": str(tmp_path)}
    assert load("guard_bash").decide(ev_b, cfg, str(tmp_path / "wt"))
    # the agent's own worktree lives under the state dir: writable, by absolute path too
    wt = state / "wt" / "demo" / "T-001-01"
    ev_own = {"tool_input": {"file_path": str(wt / "app.rb")}, "cwd": str(wt)}
    assert load("guard_write").decide(ev_own, cfg, str(wt)) is None
    assert (
        load("guard_bash").decide(
            {"tool_input": {"command": f"ruby -c {wt}/app.rb"}, "cwd": str(wt)}, cfg, str(wt)
        )
        is None
    )
    escape = {"tool_input": {"command": f"cat {wt}/../../../factory.db"}, "cwd": str(wt)}
    assert load("guard_bash").decide(escape, cfg, str(wt))
    other = {"tool_input": {"file_path": str(state / "factory.db")}, "cwd": str(wt)}
    assert load("guard_write").decide(other, cfg, str(wt))
    assert VerifyConfig().install_hooks is True
    assert json.dumps(cfg)  # config shape used by install_hooks
