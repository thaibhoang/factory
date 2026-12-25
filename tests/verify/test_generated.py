"""Dependencies and build output an agent leaves in the worktree are not changes (matefina T-004-01)."""

from __future__ import annotations

from pathlib import Path

from factory.verify.changeset import Entry, Manifest
from factory.verify.gate import drop_generated
from factory.verify.profile import load_profile

UI = "services/frontend"
NEXT, DEPS = f"{UI}/.next", f"{UI}/node_modules"


def _write(root: Path, *paths: str) -> None:
    for p in paths:
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text("x")


def test_generated_and_dependency_dirs_are_deleted(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    _write(wt, f"{NEXT}/types/a.d.ts", f"{DEPS}/x/a.test.ts", f"{UI}/lib/a.ts")
    # left by an earlier run: a test file in an ignored dir is tracked at the pin
    base = Manifest({f"{NEXT}/a.test.ts": Entry("1"), f"{UI}/lib/a.ts": Entry("2")}, (f"{NEXT}/",), "sha")
    out = drop_generated(wt, base, load_profile("finamate"), tmp_path / "deps")
    assert not (wt / NEXT).exists() and not (wt / DEPS).exists()
    assert (wt / UI / "lib/a.ts").exists()
    assert set(out.files) == {f"{UI}/lib/a.ts"}  # no "deleted test" finding
    assert (out.ignored, out.base_sha) == (base.ignored, "sha")


def test_own_dependencies_stay_without_a_factory_copy(tmp_path: Path) -> None:
    _write(tmp_path, f"{DEPS}/x/a.js")
    drop_generated(tmp_path, Manifest({}), load_profile("finamate"), None)
    assert (tmp_path / DEPS / "x/a.js").exists()


def test_a_dir_with_project_files_stays(tmp_path: Path) -> None:
    _write(tmp_path, f"{NEXT}/tracked.ts")
    base = Manifest({f"{NEXT}/tracked.ts": Entry("1")})
    assert drop_generated(tmp_path, base, load_profile("finamate"), None).files == base.files
    assert (tmp_path / NEXT / "tracked.ts").exists()


def test_never_deletes_through_a_symlink(tmp_path: Path) -> None:
    out, wt = tmp_path / "outside", tmp_path / "wt"
    _write(out, ".next/keep")
    (wt / "services").mkdir(parents=True)
    (wt / UI).symlink_to(out)
    drop_generated(wt, Manifest({}), load_profile("finamate"), None)
    assert (out / ".next/keep").exists()


def test_every_python_service_venv_of_finamate_is_dropped(tmp_path: Path) -> None:
    venvs = [f"services/{s}/.venv" for s in ("ai-service", "csv-parser", "data-pipeline")]
    _write(tmp_path, *(f"{v}/lib/test_x.py" for v in venvs))
    drop_generated(tmp_path, Manifest({}), load_profile("finamate"), None)
    assert not any((tmp_path / v).exists() for v in venvs)
