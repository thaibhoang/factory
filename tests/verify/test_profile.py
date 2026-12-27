"""Profiles, globs, command rendering and the repo contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.verify.anticheat import blank_comments
from factory.verify.globs import match
from factory.verify.profile import (
    PROFILE_NAMES,
    Step,
    detect_profile,
    is_config,
    load_profile,
    related_tests,
    render,
    repo_contract,
)


@pytest.mark.parametrize(
    ("path", "pattern", "ok"),
    [
        ("a/b/x_test.go", "*_test.go", True),
        ("x_test.go", "*_test.go", True),
        (".github/workflows/ci.yml", ".github/**", True),
        ("tests/acc/a.py", "tests/**/*.py", True),
        ("tests/a.py", "tests/**/*.py", True),
        ("src/tests/a.py", "tests/**", False),
        ("./calc/x.go", "calc/*.go", True),
        ("calc/sub/x.go", "calc/*.go", False),
    ],
)
def test_glob(path: str, pattern: str, ok: bool) -> None:
    assert match(path, pattern) is ok


def test_all_profiles_load_with_steps_and_globs() -> None:
    for name in PROFILE_NAMES:
        p = load_profile(name)
        assert p.steps and p.test_globs and p.skip_markers and p.assert_patterns and p.format
    with pytest.raises(ValueError, match="unknown verify profile"):
        load_profile("cobol")


def test_detect_profile(tmp_path: Path) -> None:
    assert detect_profile(tmp_path) is None
    (tmp_path / "pyproject.toml").write_text("")
    assert detect_profile(tmp_path) == "python"
    (tmp_path / "go.mod").write_text("")
    assert detect_profile(tmp_path) == "go"


def test_render_quotes_and_skips_empty_changed_scope(tmp_path: Path) -> None:
    go = load_profile("go")
    (tmp_path / "calc").mkdir()
    for f in ("main.go", "calc/a.go", "calc/a_test.go", "we ird.go"):
        (tmp_path / f).write_text("")
    test = next(s for s in go.steps if s.name == "test")
    changed = ["calc/a.go", "calc/a_test.go", "main.go", "gone.go", "README.md"]
    assert render(test, tmp_path, go, changed, "abc", race=True) == "go test -count=1 -v -race . ./calc"
    assert render(test, tmp_path, go, ["README.md"], "abc", race=False) is None
    lint = next(s for s in go.steps if s.name == "lint")
    assert render(lint, tmp_path, go, [], "s", race=False) is None  # no patch: nothing to lint against
    patch = tmp_path / "a b;rm.patch"
    assert render(lint, tmp_path, go, [], "s", race=False, patch=patch) == (
        f"golangci-lint run --new-from-patch='{patch}'"
    )
    base = Step(name="c", cmd="make verify-changed BASE={base}")
    assert render(base, tmp_path, go, [], "a b;rm", race=False) == "make verify-changed BASE='a b;rm'"
    files = Step(name="x", cmd="fmt {files}", scope="changed")
    assert render(files, tmp_path, go, ["we ird.go"], "s", race=False) == "fmt './we ird.go'"


def test_related_tests(tmp_path: Path) -> None:
    py = load_profile("python")
    for f in (
        "pkg/calc.py",
        "tests/test_calc.py",
        "tests/test_calculator.py",
        "tests/test_other.py",
        "node_modules/test_calc.py",
    ):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("")
    assert related_tests(tmp_path, py, ["pkg/calc.py", "tests/test_other.py"]) == [
        "tests/test_calc.py",
        "tests/test_other.py",
    ]


def test_repo_contract_prefers_verify_changed(tmp_path: Path) -> None:
    assert repo_contract(tmp_path) is None
    (tmp_path / "Makefile").write_text("verify:\n\tgo test ./...\n")
    assert repo_contract(tmp_path) == Step(name="make-verify", cmd="make verify", timeout_s=1800)
    (tmp_path / "Makefile").write_text("verify:\n\ttrue\nverify-changed:\n\ttrue\n")
    step = repo_contract(tmp_path)
    assert step is not None and step.cmd == "make verify-changed BASE={base}"


def test_python_ts_joins_both_profiles_and_keeps_their_rules_apart(tmp_path: Path) -> None:
    p, py = load_profile("python-ts"), load_profile("python")
    assert p.steps[: len(py.steps)] == py.steps  # copied, as `extends` replaces a key as a whole
    assert p.is_test("tests/test_a.py") and p.is_test("ui/src/App.test.tsx")
    for path in (
        "uv.lock",
        "ui/package-lock.json",
        "ui/tsconfig.json",
        "ui/eslint.config.js",
        "ui/vite.config.ts",
    ):
        assert is_config(path, p), path
    text = "a // b  # c\n"
    assert blank_comments(text, p, "x.py") == "a // b     \n"
    assert blank_comments(text, p, "ui/x.ts") == "a          \n"

    for f in ("src/app.py", "tests/test_app.py", "ui/src/App.tsx", "ui/src/App.test.tsx"):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("")

    def runs(*changed: str) -> dict[str, str]:
        cmds = {s.name: render(s, tmp_path, p, list(changed), "base", False) for s in p.steps}
        return {name: cmd for name, cmd in cmds.items() if cmd}

    ui = runs("ui/src/App.tsx")
    assert set(ui) == {"ui-typecheck", "ui-lint", "ui-test", "ui-build"}
    assert set(runs("src/app.py")) == {"lint", "typecheck", "test"}
    both = runs("src/app.py", "ui/src/App.tsx")
    assert "test_app.py" in both["test"] and "App.test.tsx" not in both["test"]  # pytest gets no UI test


def test_finamate_runs_the_checks_of_the_changed_language(tmp_path: Path) -> None:
    p = load_profile("finamate")
    go, py = "services/tax/internal/calc/tax.go", "libs/finamate/src/finamate/a.py"
    ui = "services/frontend/lib/a.ts"
    for f in (go, py, ui, "docs/a.md"):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("")

    def runs(changed: str) -> set[str]:
        return {s.name for s in p.steps if render(s, tmp_path, p, [changed], "base", False)}

    assert runs(go) == {"go-build", "go-vet", "go-vet-integration", "go-modules", "go-lint", "go-test"}
    assert runs(py) == {"py-lint", "py-typecheck", "py-test"}
    assert runs(ui) == {"ui-typecheck", "ui-lint", "ui-test"}
    assert runs("docs/a.md") == set()
    for path in ("go.work", "services/tax/go.sum", "services/csv-parser/requirements.txt", ".golangci.yml",
                 "services/frontend/package-lock.json", "services/frontend/vitest.config.ts"):  # fmt: skip
        assert is_config(path, p), path
    for path in (
        "services/tax/a_test.go",
        "libs/finamate/tests/test_a.py",
        "services/frontend/lib/a.test.ts",
    ):
        assert p.is_test(path), path
    text = "a // b  # c\n"
    assert blank_comments(text, p, "x.py") == "a // b     \n"
    assert blank_comments(text, p, "x.go") == blank_comments(text, p, "x.ts") == "a          \n"
