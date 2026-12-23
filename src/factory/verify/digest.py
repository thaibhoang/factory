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
_PYTEST = re.compile(r"^(FAILED|ERROR) (\S+?)(?:::(.*?))?(?: - (.*))?$")
_PY_SECTION = re.compile(r"^=+ (FAILURES|ERRORS|short test summary info|warnings summary)\b.*=+$")
_PY_ERR_HEAD = re.compile(r"^_+ ERROR (?:collecting|at setup of|at teardown of) (\S+?)(?:::\S+)? _+$")
_GO_RUN = re.compile(r"^\s*=== (?:RUN|CONT)\s+(\S+)")
_GO_PKG = re.compile(r"^(?:FAIL|ok)\s+(\S+)(?:\s|$)")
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
    """`file_test.go:12: msg` lines attributed to the running test (`=== RUN` with -v, `--- FAIL:` without),
    `TestX failed` when a failing test printed no location; build errors as fileline. Bare file names are
    qualified with the package from the following `FAIL\t<pkg>` line (`<import path>/x_test.go`; the runner
    maps the module path to the repo dir)."""
    probs: list[Problem] = []
    pending: list[int] = []  # problems with a bare file name, waiting for their package line
    test: str | None = None
    located: set[str] = set()
    failed: str | None = None  # `--- FAIL` seen; its locations may follow (without -v) or came before (-v)

    def flush() -> None:
        nonlocal failed
        if failed and failed not in located and not any(t.startswith(failed + "/") for t in located):
            probs.append(Problem(None, f"{failed} failed"))
        failed = None

    for raw in out.splitlines():
        if m := _GO_RUN.match(raw):
            flush()
            test = m.group(1)
            continue
        if m := _GO_FAIL.match(raw):
            flush()
            failed = test = m.group(1)
            continue
        if m := _GO_PKG.match(raw):
            flush()
            for i in pending:
                probs[i] = Problem(f"{m.group(1)}/{probs[i].at}", probs[i].msg)
            pending, test = [], None
            continue
        if m := _FILELINE.match(raw):
            msg = _cut(m.group(4))
            if "/" not in m.group(1):
                pending.append(len(probs))
            probs.append(Problem(_at(m.group(1), m.group(2), m.group(3)), f"{test}: {msg}" if test else msg))
            if test:
                located.add(test)
        elif raw.startswith("panic:") and not probs:
            probs.append(Problem(None, _cut(raw)))
    flush()
    return probs


def pytest(out: str) -> list[Problem]:
    """`FAILED path::test - msg` / `ERROR path - msg` summary lines. FAILED lines are located, in order, by
    the `--tb=line` `path:line: msg` lines of the FAILURES section; collection ERRORs take the last `E   …`
    line of their ERRORS block as the message."""
    section, err_target = "", ""
    locs: list[tuple[str, str]] = []  # (path, path:line), FAILURES order
    err_msg: dict[str, str] = {}
    summary: list[re.Match[str]] = []
    for raw in out.splitlines():
        if m := _PY_SECTION.match(raw):
            section = m.group(1).lower()
            continue
        if section == "failures" and (m := _FILELINE.match(raw)):
            locs.append((m.group(1), _at(m.group(1), m.group(2))))
        elif section == "errors":
            if m := _PY_ERR_HEAD.match(raw):
                err_target = m.group(1)
            elif raw.startswith("E   ") and err_target:
                err_msg[err_target] = raw[4:].strip()
        elif m := _PYTEST.match(raw.strip()):
            summary.append(m)
    probs: list[Problem] = []
    for m in summary:
        kind, path, test, msg = m.group(1), m.group(2), m.group(3), m.group(4)
        at: str | None = path
        if kind == "FAILED":
            i = next((k for k, (p, _) in enumerate(locs) if p == path or p.endswith("/" + path)), None)
            if i is not None:
                at = locs.pop(i)[1]
        else:
            msg = err_msg.get(path) or msg
        msg = msg or kind.lower()
        probs.append(Problem(at, _cut(f"{test}: {msg}" if test else msg)))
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
