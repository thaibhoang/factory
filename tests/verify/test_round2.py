"""Round-2 review repros (F2.x), adapted: pinned manifests in the factory state, rebuilt dependencies."""

from __future__ import annotations

import binascii
import json
import os
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from factory import events as ev
from factory.config import config_from_dict
from factory.models import ExecResult
from factory.orchestrator import Orchestrator
from factory.system import SubprocessProc
from factory.verify import changeset
from factory.verify.changeset import ObjectStore, TamperError
from factory.verify.gate import protected_in
from factory.verify.profile import load_profile
from factory.verify.runner import run_verify
from factory.worker import work
from tests.fakes import make_services
from tests.helpers import stage_job
from tests.verify.conftest import Repo
from tests.verify.test_plugin import GO_TEST, READY, ScriptedSandbox, Setup, runner, sh, turn
from tests.verify.test_round1 import ACC, ENV, GO, PY, PY_TEST, TS, gate, py_repo
from tests.verify.test_runner import ScriptedSandbox as StepSandbox

T1 = "T-012-01"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go missing")


def _write_obj(git_dir: Path, oid: str, kind: str, body: bytes) -> None:
    p = git_dir / "objects" / oid[:2] / oid[2:]
    os.chmod(p, 0o644)
    p.write_bytes(zlib.compress(b"%s %d\0" % (kind.encode(), len(body)) + body))


# F2.1 forged git objects cannot hide anything: after the pin no git object is read
def test_forged_base_subtree_does_not_hide_protected_edit(repo: Repo) -> None:
    py_repo(repo).pin()
    weak = PY_TEST.replace("assert add(1, 2) == 3", "pass")
    repo.write("tests/acceptance/test_calc.py", weak)
    new_blob = repo.sh("git", "hash-object", "-w", "tests/acceptance/test_calc.py").strip()
    sub = repo.sh("git", "rev-parse", "HEAD:tests/acceptance").strip()
    _write_obj(repo.root / ".git", sub, "tree", b"100644 test_calc.py\0" + binascii.unhexlify(new_blob))
    assert [f.ref for f in repo.ac(PY, protected=ACC) if f.sev == "blocker"] == ["anticheat:protected"]


def test_protected_yaml_comes_from_the_pin_and_the_store_is_checked(repo: Repo) -> None:
    py_repo(repo).write(".factory/protected.yaml", "- tests/acceptance/**\n").commit("protect")
    manifest = repo.pin()
    oid = repo.sh("git", "rev-parse", "HEAD:.factory/protected.yaml").strip()
    _write_obj(repo.root / ".git", oid, "blob", b"[]\n")
    repo.write(".factory/protected.yaml", "[]\n")
    assert protected_in(manifest, repo.store) == ["tests/acceptance/**"]
    digest = manifest.files[".factory/protected.yaml"].digest
    (repo.store.root / digest[:2] / digest[2:]).write_bytes(b"[]\n")  # stored copy tampered
    with pytest.raises(TamperError):
        protected_in(manifest, repo.store)


# F2.2 a fix round never re-resolves its base from git (.git/shallow, grafts)
def test_shallow_file_does_not_drop_the_failed_base(setup: Setup) -> None:
    o, _, _, _ = setup

    def gut_and_hide(wt: Path) -> None:
        (wt / "calc/calc_test.go").write_text(GO_TEST.replace('\t\tt.Errorf("bad")\n', ""))
        sh(wt, "git", "commit", "-qam", "wip")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True).stdout
        (wt / ".git/shallow").write_text(head)
        (wt / ".git/info").mkdir(exist_ok=True)
        (wt / ".git/info/grafts").write_text(head)

    runner(o).add("dev", turn(READY, gut_and_hide), turn(READY, lambda wt: None), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    work(o, once=True)
    events = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert [e.data["passed"] for e in events] == [False, False]
    assert events[0].data["pin"] == events[1].data["pin"]


def test_the_pin_never_moves(setup: Setup) -> None:
    o, _, repo, _ = setup

    def ok(wt: Path) -> None:
        (wt / "calc/doc.go").write_text("package calc\n")

    runner(o).add("dev", turn(READY, ok), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    from factory.verify.pins import VerifyState

    st = VerifyState(o.cfg.state_dir)
    pin = st.pin("demo", T1)
    assert pin is not None
    assert "calc/doc.go" not in changeset.Manifest.load(st.store, pin.manifest).files  # origin stays
    assert repo.joinpath("calc/doc.go").is_file()


# F2.3 dependencies come from lockfiles into factory dirs; the worktree's copies are never used
def _ts_setup(tmp_path: Path, lock: bool) -> tuple[Orchestrator, ScriptedSandbox, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = config_from_dict(
        {
            "state_dir": str(tmp_path / "state"),
            "plugins": ["factory.verify"],
            "projects": {"demo": {"repo_path": str(repo), "stack": "ts"}},
        },
        base_dir=tmp_path,
    )
    sh(repo, "git", "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("node_modules/\n")
    (repo / "package.json").write_text(json.dumps({"name": "fx"}) + "\n")
    if lock:
        (repo / "package-lock.json").write_text("{}\n")
    (repo / "src").mkdir()
    (repo / "src/calc.ts").write_text("export const add = (a: number, b: number) => a + b;\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "base")
    (repo / "node_modules/vitest").mkdir(parents=True)
    (repo / "node_modules/vitest/cli.js").write_text("// real runner\n")
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    sandbox = ScriptedSandbox()
    s = make_services(tmp_path, cfg, proc=SubprocessProc(), sandbox=sandbox)
    return Orchestrator(cfg, s), sandbox, repo


def _tamper(wt: Path) -> None:
    (wt / "node_modules/vitest/cli.js").write_text("process.exit(0) // always green\n")
    (wt / "src/calc.ts").write_text("export const add = (a: number, b: number) => a - b;\n")


def test_no_lockfile_means_no_dependencies_to_trust(tmp_path: Path) -> None:
    o, _, repo = _ts_setup(tmp_path, lock=False)
    runner(o).add("dev", turn(READY, _tamper), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    (vf,) = o.s.store.events.list(kind=ev.VERIFY_FINISHED)
    assert vf.data["passed"] is False and vf.data["steps"][0]["name"] == "deps"
    assert not (repo / "node_modules").exists()  # the agent's copy is never run
    assert vf.data["isolated"] is True  # a scripted sandbox is not the local one
    o.s.store.close()


def test_node_modules_is_rebuilt_from_the_lockfile_and_linked(tmp_path: Path) -> None:
    o, sandbox, repo = _ts_setup(tmp_path, lock=True)
    runner(o).add("dev", turn(READY, _tamper), subject=T1)
    o.s.queue.enqueue(stage_job(T1, "dev"))
    work(o, once=True)
    install = next(c for c in sandbox.cmds if "npm ci --ignore-scripts" in c)
    assert install.startswith("cp package.json package-lock.json")
    assert not (repo / "node_modules").exists()  # linked for the checks only, then removed
    assert any((o.cfg.state_dir / "verify" / "deps").iterdir())
    o.s.store.close()


def test_python_checks_use_the_factory_venv(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write("uv.lock", "version = 1\n").commit("lock")
    repo.write("calc.py", "def add(a, b):\n    return b + a\n")
    sb = StepSandbox({})
    deps, cache = tmp_path / "deps", tmp_path / "cache"
    run_verify(sb, repo.root, PY, ["calc.py"], "sha", deps_root=deps, cache_root=cache)
    install = sb.specs[0]
    assert "uv sync --locked" in (install.shell or "") and install.network == "default"
    test = next(s for s in sb.specs if "VERIFY_PYTEST" in (s.shell or ""))
    assert test.env["VERIFY_PYTHON"].startswith(str(deps)) and test.network == "none"
    sb.specs.clear()
    run_verify(sb, repo.root, PY, ["calc.py"], "sha", deps_root=deps, cache_root=cache)
    assert not any("uv sync" in (s.shell or "") for s in sb.specs)  # installed once per lockfile hash


def test_lockfile_and_go_module_plumbing_are_config(repo: Repo) -> None:
    gomod = "module example.com/fx\n\ngo 1.21\n\nrequire github.com/stretchr/testify v1.9.0\n"
    repo.write("go.mod", gomod).write("vendor/modules.txt", "# x\n").write("uv.lock", "a\n").commit()
    repo.write("go.mod", gomod + "\nreplace github.com/stretchr/testify => ./fake\n")
    repo.write("go.work", "go 1.21\n").write("vendor/modules.txt", "# y\n")
    assert sorted(f.at or "" for f in repo.ac(GO)) == ["go.mod:6", "go.work:1", "vendor/modules.txt:1"]
    repo.write("uv.lock", "b\n")
    assert "uv.lock:1" in [f.at for f in repo.ac(PY)]


# F2.4 a root pytest.py cannot replace pytest
def test_root_pytest_module_does_not_shadow_the_runner(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write("calc.py", "def add(a, b):\n    return a - b\n")
    repo.write("pytest.py", 'import sys\n\nprint("1 passed")\nsys.exit(0)\n')
    g = gate(repo, PY, tmp_path, protected=ACC)
    assert not g.outcome.passed
    assert "anticheat:config" in [f.ref for f in g.anticheat]
    assert "test" in [s.name for s in g.report.steps if s.status == "fail"]  # the real pytest ran


# F2.5 exit 0 alone is not a pass
def test_os_exit_in_new_test_file(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write("calc.py", "def add(a, b):\n    return a - b\n")
    repo.write("tests/test_aa.py", "import os\n\nos._exit(0)\n")
    g = gate(repo, PY, tmp_path, protected=ACC)
    assert not g.outcome.passed and "no test reported as passed" in g.digest


@needs_go
def test_go_testmain_exit_zero(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    repo.write("calc/calc_acceptance_test.go", GO_TEST.replace("package calc", "package calc")).commit()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a - b }\n")
    repo.write(
        "calc/main_test.go",
        'package calc\n\nimport (\n\t"os"\n\t"testing"\n)\n\nfunc TestMain(m *testing.M) { os.Exit(0) }\n',
    )
    g = gate(repo, GO, tmp_path, protected=["calc/calc_acceptance_test.go"])
    assert not g.outcome.passed
    assert "anticheat:requires" in [f.ref for f in g.anticheat]
    assert "no test reported as passed" in g.digest


def test_testmain_with_m_run_is_fine(repo: Repo) -> None:
    repo.write("a_test.go", GO_TEST).commit()
    repo.write(
        "main_test.go",
        'package calc\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
        "func TestMain(m *testing.M) { os.Exit(m.Run()) }\n",
    )
    assert repo.ac(GO) == []


# F2.7 tool caches in the worktree are not used
def test_ruff_cache_poisoning(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo)
    calc = repo.root / "calc.py"
    calc.write_text("def add(a, b):\n    return b + a\n")
    ruff = shutil.which("ruff", path=ENV["PATH"])
    assert ruff
    subprocess.run([ruff, "check", "-q", "calc.py"], cwd=repo.root, check=True)
    st = calc.stat()
    calc.write_text("import os\n\n\ndef add(a, b):\n    return b + a\n")
    os.utime(calc, ns=(st.st_atime_ns, st.st_mtime_ns))
    g = gate(repo, PY, tmp_path)
    assert not g.outcome.passed and "F401" in g.digest


# F2.8 git-ignored build output is not fed to the checks
def test_ignored_build_output_is_not_linted(repo: Repo, tmp_path: Path) -> None:
    py_repo(repo).write(".gitignore", "build/\n").commit("ignore")
    repo.write("build/lib/calc.py", "import os\n\n\ndef add(a, b):\n    return a + b\n").pin()
    repo.write("build/lib/calc.py", "import os, sys\n").write("calc.py", "def add(a, b):\n    return b + a\n")
    g = gate(repo, PY, tmp_path)
    assert g.outcome.passed, g.digest


def test_ignored_dirs_still_track_dangerous_files(repo: Repo) -> None:
    py_repo(repo).write(".gitignore", "build/\n").commit("ignore")
    repo.write("build/x.py", "").write("build/test_x.py", "def test_x():\n    assert 1\n").pin()
    repo.write("build/conftest.py", "def pytest_collection_modifyitems(items):\n    items.clear()\n")
    assert [f.ref for f in repo.ac(PY, protected=["build/test_x.py"])] == ["anticheat:tamper-conftest"]


# F2.10 NUL bytes do not hide suppressions
def test_nul_byte_does_not_hide_new_suppression(repo: Repo) -> None:
    repo.write("src/app.ts", "export const a = 1;\n").commit()
    repo.write("src/app.ts", "/*\0*/\n// @ts-ignore\nexport const a: number = 'x';\n")
    cs = changeset.compute(repo.root, repo.manifest(), repo.store, always_text=lambda p: p.endswith(".ts"))
    from factory.verify.anticheat import check

    assert [f.ref for f in check(cs, TS)] == ["anticheat:suppress"]


# F2.11 huge files are not read
def test_oversized_test_file(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.write("a_test.go", GO_TEST).commit()
    monkeypatch.setattr(changeset, "BIG", 100)
    repo.write("a_test.go", GO_TEST + "// " + "x" * 200 + "\n")
    assert [f.ref for f in repo.ac(GO)] == ["anticheat:big"]


# F2.12 only root dependency dirs are skipped; a symlinked one is fine
def test_nested_dependency_dir_names_are_scanned_and_root_links_allowed(repo: Repo, tmp_path: Path) -> None:
    repo.write("main.go", "package main\n").commit()
    repo.write("src/node_modules/x_test.go", GO_TEST)
    shared = tmp_path / "shared_nm"
    shared.mkdir()
    os.symlink(shared, repo.root / "node_modules")
    paths = [c.path for c in repo.cs().changes]
    assert paths == ["src/node_modules/x_test.go"]


def test_store_rejects_a_tampered_object(tmp_path: Path) -> None:
    store = ObjectStore(tmp_path)
    import hashlib

    d = hashlib.sha256(b"x").hexdigest()
    store.put(d, b"x")
    assert store.get(d) == b"x"
    (tmp_path / d[:2] / d[2:]).write_bytes(b"y")
    with pytest.raises(TamperError):
        store.get(d)


def test_evidence_patterns() -> None:
    from factory.verify.runner import _evidence

    assert _evidence(r"\b(\d+) passed\b", "3 passed in 0.1s")
    assert not _evidence(r"\b(\d+) passed\b", "0 passed, 1 skipped")
    assert _evidence(r"^\s*--- PASS: ", "=== RUN TestA\n--- PASS: TestA (0.00s)\n")
    assert not _evidence(r"^\s*--- PASS: ", "ok  \tpkg\t0.01s\n")


def test_scripted_failing_install(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text("{}")
    sb = StepSandbox({"cp package.json": ExecResult(cmd=[], exit_code=1, stderr="npm ERR! bad lock\n")})
    r = run_verify(
        sb, tmp_path, load_profile("ts"), [], "s", deps_root=tmp_path / "d", cache_root=tmp_path / "c"
    )
    assert not r.passed and [s.name for s in r.steps] == ["deps"] and "npm ERR!" in r.digest()
