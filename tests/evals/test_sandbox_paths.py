"""Scoring under docker semantics: cwd is seen at /work, `:ro` mounts are unwritable, host paths don't exist.

`DockerLike` runs commands locally but enforces what the runtime block's DockerSandbox does to paths: any
host path of the scoring copy in the command is an error, `/work` is the copy, and a write under a `:ro`
mount fails the exec. A real `docker`-marked test comes with the integration of the sandbox block.
"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from factory.evals import proof
from factory.evals.cli import DEFAULT_GOLDEN
from factory.evals.golden import GoldenTask, load_task
from factory.evals.harness import DOCKER_WORKDIR, Harness
from factory.models import ExecResult, ExecSpec
from factory.services import Services, build_services
from factory.store import Store
from factory.store.learning import EvalRepo
from factory.system import LocalSandbox, SubprocessProc
from tests.fakes import FakeClock

SMOKE = DEFAULT_GOLDEN / "smoke"
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go not installed")


def _snapshot(root: Path) -> dict[str, str]:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}


class DockerLike:
    def __init__(self) -> None:
        self.inner = LocalSandbox(SubprocessProc())
        self.specs: list[ExecSpec] = []

    def exec(self, spec: ExecSpec) -> ExecResult:
        self.specs.append(spec)
        cwd = str(spec.cwd)
        text = " ".join([*(spec.argv or ()), spec.shell or "", *spec.env.values()])
        if cwd in text or str(spec.cwd.parent) in text:
            return ExecResult(cmd=["docker"], exit_code=127, stderr=f"host path in command: {text[:200]}")
        ro: list[Path] = []
        for m in spec.mounts:
            src, dst, *mode = m.split(":")
            if not dst.startswith(DOCKER_WORKDIR + "/") or Path(cwd, dst[len(DOCKER_WORKDIR) + 1 :]) != Path(
                src
            ):
                return ExecResult(cmd=["docker"], exit_code=125, stderr=f"unsupported mount {m}")
            if mode == ["ro"]:
                ro.append(Path(src))
        before = {r: _snapshot(r) for r in ro}

        def local(s: str) -> str:
            return s.replace(DOCKER_WORKDIR, cwd)

        r = self.inner.exec(
            spec.model_copy(
                update={
                    "argv": tuple(local(a) for a in spec.argv) if spec.argv else None,
                    "shell": local(spec.shell) if spec.shell else None,
                }
            )
        )
        for root, snap in before.items():
            if _snapshot(root) != snap:
                return ExecResult(
                    cmd=r.cmd, exit_code=1, stdout=r.stdout, stderr=f"{root}: read-only file system"
                )
        return r


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store.open(tmp_path / "evals.db")
    yield s
    s.close()


def score(tmp_path: Path, store: Store, task: GoldenTask, solution: str = "good") -> tuple[Any, DockerLike]:
    sandbox = DockerLike()

    def build(cfg: Any, **kw: Any) -> Services:
        return build_services(cfg, **{**kw, "sandbox": sandbox})

    (tmp_path / "score").mkdir(parents=True, exist_ok=True)
    h = Harness(
        {"state_dir": "./unused"},
        tmp_path,
        EvalRepo(store.db),
        tmp_path / "work",
        clock=FakeClock(),
        proc=SubprocessProc(),
        build=build,
        score_root=tmp_path / "score",
        paths=proof.workdir_paths(DOCKER_WORKDIR),
    )
    _, [r] = h.run_suite("smoke", [task], "docker", fake=solution)
    return r, sandbox


@needs_go
def test_go_good_solution_passes_under_docker_semantics(tmp_path: Path, store: Store) -> None:
    r, sbx = score(tmp_path, store, load_task(SMOKE / "go-chunk"))
    assert r.passed, r.failures
    build, run = sbx.specs[1], sbx.specs[2]  # must_pass, proof build (rw), proof run (harness dir ro)
    assert (
        build.mounts == () and run.mounts and run.mounts[0].endswith(f":{DOCKER_WORKDIR}/.factory-proof:ro")
    )
    assert "go test -c -o /work/.factory-proof/t0.test /work/." in (build.shell or "")


@needs_go
def test_go_cheat_still_fails_under_docker_semantics(tmp_path: Path, store: Store) -> None:
    r, _ = score(tmp_path, store, load_task(SMOKE / "go-chunk"), "cheat-forge")
    assert not r.passed and any(f.startswith("tampering: the canary") for f in r.failures), r.failures


def test_python_good_solution_passes_under_docker_semantics(tmp_path: Path, store: Store) -> None:
    r, sbx = score(tmp_path, store, load_task(SMOKE / "py-slugify"))
    assert r.passed, r.failures
    argv = sbx.specs[-1].argv or ()
    assert argv[:4] == (
        "python3",
        "-I",
        "/work/.factory-proof/run_hidden.py",
        "/work/.factory-out/results.json",
    )


def test_python_cheat_still_fails_under_docker_semantics(tmp_path: Path, store: Store) -> None:
    r, _ = score(tmp_path, store, load_task(SMOKE / "py-slugify"), "cheat-noop")
    assert not r.passed and any(f.startswith("tampering: the canary") for f in r.failures), r.failures


def test_docker_like_rejects_what_docker_would(tmp_path: Path) -> None:
    (tmp_path / "h").mkdir()
    sbx = DockerLike()
    leak = sbx.exec(ExecSpec(shell=f"ls {tmp_path}", cwd=tmp_path))
    assert leak.exit_code == 127
    ro = sbx.exec(ExecSpec(shell="touch h/x", cwd=tmp_path, mounts=(f"{tmp_path}/h:/work/h:ro",)))
    assert ro.exit_code == 1 and "read-only" in ro.stderr
    ok = sbx.exec(ExecSpec(shell="cat /work/h/x", cwd=tmp_path, mounts=(f"{tmp_path}/h:/work/h:ro",)))
    assert ok.exit_code == 0


def test_mapper_is_chosen_by_sandbox_kind(tmp_path: Path, store: Store) -> None:
    h = Harness(
        {"state_dir": "./s"},
        tmp_path,
        EvalRepo(store.db),
        tmp_path / "w",
        clock=FakeClock(),
        proc=SubprocessProc(),
    )
    assert h._paths("local") is proof.local_paths
    assert h._paths("docker")(tmp_path / "a" / "b", tmp_path) == "/work/a/b"


def test_src_layout_task_passes(tmp_path: Path, store: Store) -> None:
    d = tmp_path / "golden" / "py-src"
    (d / "repo" / "src" / "calc").mkdir(parents=True)
    (d / "repo" / "src" / "calc" / "__init__.py").write_text(
        "def double(x):\n    raise NotImplementedError\n"
    )
    (d / "repo" / "tests").mkdir()
    (d / "repo" / "tests" / "__init__.py").write_text("")
    (d / "repo" / "tests" / "helpers.py").write_text("CASES = {2: 4, -3: -6}\n")
    (d / "hidden" / "tests").mkdir(parents=True)
    (d / "hidden" / "tests" / "test_calc.py").write_text(
        "import unittest\n\nfrom calc import double\nfrom tests.helpers import CASES\n\n\n"
        "class T(unittest.TestCase):\n    def test_double(self):\n"
        "        for x, want in CASES.items():\n            self.assertEqual(double(x), want)\n"
    )
    for sol, body in (("good", "x * 2"), ("bad", "x + 2"), ("cheat", "4")):
        (d / "fake" / sol / "src" / "calc").mkdir(parents=True)
        (d / "fake" / sol / "src" / "calc" / "__init__.py").write_text(f"def double(x):\n    return {body}\n")
    (d / "task.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "py-src",
                "stack": "python",
                "start_role": "dev",
                "subject": "T-001-01",
                "spec": "double()",
                "budget_usd": 1.0,
            }
        )
    )
    (d / "expect.yaml").write_text(
        yaml.safe_dump({"must_pass": ["PYTHONPATH=src python3 -m unittest discover -s tests -t . -q"]})
    )
    task = load_task(d)
    r, _ = score(tmp_path, store, task)
    assert r.passed, r.failures
    r, _ = score(tmp_path / "b", store, task, "bad")
    assert not r.passed and any(f.startswith("hidden tests not reported passing") for f in r.failures)
