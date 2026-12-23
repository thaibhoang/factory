"""Signatures: rephrasings on other lines/files/IDs collide; a different rule/sev/language does not."""

from __future__ import annotations

import pytest

from factory.learning.signatures import keywords, path_pattern, signature


def f(msg: str, at: str = "", sev: str = "major") -> dict[str, str]:
    return {"id": "X.F1", "sev": sev, "at": at, "msg": msg, "source": "gate"}


@pytest.mark.parametrize(
    ("one", "two"),
    [
        (
            f("Error from os.Open is not checked (line 42)", "internal/store/db.go:42"),
            f("T-099-01.F2: error from os.Open ignored on line 7", "cmd/tool/main_2.go:7"),
        ),
        (
            f("Missing input validation for age", "api/users.go:10"),
            f("No validation of the age input", "svc/v2/handler.go:88"),
        ),
        (
            f("error returned by `f.Close()` is ignored", "a.go:1"),
            f("The error returned by `rows.Close()` is swallowed", "b.go:99"),
        ),
        (
            f("Unused import 'os' in FEAT-012", "pkg/x.py:3"),
            f('unused import "sys" (FEAT-120)', "tools/gen_17.py:1"),
        ),
        (
            f("Missing tests for the error path", "x_test.go:5"),
            f("tests missing for error paths", "y/z_test.go"),
        ),
        (f("file is not closed", "a.go"), f("file isn't closed", "b.go")),
        (f("close the file", "a.go"), f("closes the file", "b.go")),
        (f("config can't be parsed", "a.go"), f("config cannot be parsed", "b.go")),
        (f("it won't retry", "a.go"), f("it will not retry", "b.go")),
        (f("the handler doesn't validate input", "a.go"), f("handler does not validate inputs", "b.go")),
    ],
)
def test_same_issue_same_signature(one: dict[str, str], two: dict[str, str]) -> None:
    assert signature(one) == signature(two)
    assert signature(one).id == signature(two).id


@pytest.mark.parametrize(
    ("one", "two"),
    [
        (f("error from os.Open not checked", "a.go"), f("missing input validation for age", "a.go")),  # rule
        (f("missing tests for the error path", "a.go"), f("missing tests for the error path", "a_test.go")),
        (f("unused variable", "a.go"), f("unused variable", "a.py")),  # language
        (f("unused variable", "a.go", sev="major"), f("unused variable", "a.go", sev="minor")),  # severity
    ],
)
def test_different_issue_different_signature(one: dict[str, str], two: dict[str, str]) -> None:
    assert signature(one).id != signature(two).id


def test_signature_is_deterministic_and_readable() -> None:
    s = signature(f("Error from os.Open is not checked", "internal/db.go:4"))
    assert s.key == "major|go|*.go|error open uncheck"
    assert s.id == signature(f("Error from os.Open is not checked", "internal/db.go:4")).id
    assert len(s.id) == 12


def test_keywords_drop_noise() -> None:
    assert keywords("") == ()
    assert keywords("T-012-03.F4 FEAT-001 line 12 v2 0x1f") == ()
    # only code spans/quotes: their identifiers are the fallback keywords (such findings must not all merge)
    assert keywords("T-012-03.F4 `code()` 'lit' in FEAT-001") == ("code", "lit")
    assert keywords("The handler should validate the input") == ("handler", "input", "validate")


@pytest.mark.parametrize(
    ("at", "want"),
    [
        ("", ("", "")),
        ("internal/api/user_12.go:45", ("go", "*.go")),
        ("pkg/x_test.go:3:9", ("go", "*_test.go")),
        ("tests/test_api.py", ("python", "test_*.py")),
        ("web/src/App.test.tsx:1", ("ts", "*.test.tsx")),
        ("Makefile", ("", "")),
        ("docs\\README.md", ("docs", "*.md")),
    ],
)
def test_path_pattern(at: str, want: tuple[str, str]) -> None:
    assert path_pattern(at) == want
