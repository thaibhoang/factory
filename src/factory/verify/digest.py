"""Output parsers: turn a failed step's output into short `Problem`s (file:line + message)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

MSG_CHARS = 240  # one problem line, before the location


@dataclass(frozen=True)
class Problem:
    at: str | None  # path:line[:col]
    msg: str

    def line(self) -> str:
        return f"{self.at}: {self.msg}" if self.at else self.msg


_FILELINE = re.compile(r"^\s*(?:vet: )?(?:\./)?([\w./@+-]+\.\w+):(\d+)(?::(\d+))?:?\s+(.*\S)")
_TSC = re.compile(r"^([\w./@+-]+\.\w+)\((\d+),(\d+)\):\s*(.*\S)")
_GO_FAIL = re.compile(r"^\s*--- FAIL: (\S+)")
_PYTEST = re.compile(r"^(FAILED|ERROR) (\S+?)(?:::(\S+))?(?: - (.*))?$")
_RSPEC = re.compile(r"^rspec (?:\./)?(\S+:\d+) # (.*)$")
_ESLINT_ROW = re.compile(r"^\s+(\d+):(\d+)\s+(error|warning)\s+(.*?)\s{2,}(\S+)\s*$")


def _cut(s: str, n: int = MSG_CHARS) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _at(path: str, line: str, col: str | None = None) -> str:
    return f"{path}:{line}" + (f":{col}" if col else "")


def fileline(out: str) -> list[Problem]:
    """`path:line[:col]: message` lines (go build/vet, golangci-lint, ruff concise, mypy, rubocop emacs)."""
    probs: list[Problem] = []
    for raw in out.splitlines():
        m = _FILELINE.match(raw)
        if m and not m.group(4).startswith("note:"):
            probs.append(Problem(_at(m.group(1), m.group(2), m.group(3)), _cut(m.group(4))))
    return probs


def gotest(out: str) -> list[Problem]:
    """`--- FAIL: TestX` with the `file_test.go:12: msg` lines under it; build errors as fileline."""
    probs: list[Problem] = []
    test: str | None = None
    found_in_test = False
    for raw in out.splitlines():
        if m := _GO_FAIL.match(raw):
            if test and not found_in_test:
                probs.append(Problem(None, f"{test} failed"))
            test, found_in_test = m.group(1), False
            continue
        if m := _FILELINE.match(raw):
            msg = _cut(m.group(4))
            probs.append(Problem(_at(m.group(1), m.group(2), m.group(3)), f"{test}: {msg}" if test else msg))
            found_in_test = found_in_test or test is not None
        elif raw.startswith(("panic:", "FAIL\t")) and not probs:
            probs.append(Problem(None, _cut(raw)))
    if test and not found_in_test:
        probs.append(Problem(None, f"{test} failed"))
    return probs


def pytest(out: str) -> list[Problem]:
    """`FAILED path::test - msg` summary lines, located by the `--tb=line` `path:line: …` lines."""
    locs: dict[str, str] = {}
    for raw in out.splitlines():
        m = _FILELINE.match(raw)
        if m:
            locs.setdefault(m.group(1), _at(m.group(1), m.group(2)))
    probs: list[Problem] = []
    for raw in out.splitlines():
        m = _PYTEST.match(raw.strip())
        if not m:
            continue
        path, test, msg = m.group(2), m.group(3), m.group(4) or m.group(1).lower()
        at = locs.get(path) or next((v for k, v in locs.items() if k.endswith(path)), None)
        probs.append(Problem(at or path, _cut(f"{test}: {msg}" if test else msg)))
    return probs


def rspec(out: str) -> list[Problem]:
    return [Problem(m.group(1), _cut(m.group(2))) for raw in out.splitlines() if (m := _RSPEC.match(raw))]


def tsc(out: str) -> list[Problem]:
    probs = []
    for raw in out.splitlines():
        if m := _TSC.match(raw.strip()):
            probs.append(Problem(_at(m.group(1), m.group(2), m.group(3)), _cut(m.group(4))))
    return probs


def eslint(out: str) -> list[Problem]:
    """Default `stylish` output: a file header line, then `  line:col  error  message  rule` rows."""
    probs: list[Problem] = []
    path: str | None = None
    for raw in out.splitlines():
        if raw and not raw[0].isspace() and not raw.startswith("✖"):
            path = raw.strip()
        elif path and (m := _ESLINT_ROW.match(raw)) and m.group(3) == "error":
            probs.append(Problem(_at(path, m.group(1), m.group(2)), _cut(f"{m.group(4)} ({m.group(5)})")))
    return probs


PARSERS: dict[str, Callable[[str], list[Problem]]] = {
    "fileline": fileline,
    "go": fileline,
    "ruff": fileline,
    "mypy": fileline,
    "rubocop": fileline,
    "gotest": gotest,
    "pytest": pytest,
    "rspec": rspec,
    "tsc": tsc,
    "eslint": eslint,
}


def tail(out: str, n: int) -> Problem:
    lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
    return Problem(None, "\n".join(lines[-n:]) or "(no output)")


def parse(parser: str, out: str, *, tail_lines: int = 20) -> list[Problem]:
    """Problems found by `parser` (unknown name = generic); generic fallback = last `tail_lines` lines."""
    fn = PARSERS.get(parser)
    probs = fn(out) if fn else []
    return list(dict.fromkeys(probs)) or [tail(out, tail_lines)]
