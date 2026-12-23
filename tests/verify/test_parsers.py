"""Parsers on recorded tool outputs (no toolchains needed) and the digest budget."""

from __future__ import annotations

from pathlib import Path

from factory.verify.digest import Problem, parse
from factory.verify.runner import StepResult, VerifyReport

GO_BUILD = """# example.com/fx/calc
calc/sub.go:4:13: undefined: y
"""
GO_VET = """# example.com/fx/calc
# [example.com/fx/calc]
vet: calc/sub.go:4:13: undefined: y
"""
GO_TEST = """--- FAIL: TestAdd (0.00s)
    calc_test.go:7: Add(1, 2) = -1, want 3
--- FAIL: TestPanics (0.00s)
FAIL
FAIL\texample.com/fx/calc\t0.002s
"""
PYTEST = """F                                                                        [100%]
=================================== FAILURES ===================================
E   assert -1 == 3
test_calc.py:5: assert -1 == 3
=========================== short test summary info ============================
FAILED test_calc.py::test_add - assert -1 == 3
ERROR tests/test_io.py - ModuleNotFoundError: No module named 'x'
1 failed, 1 error in 0.01s
"""
RUFF = """calc.py:3:8: F401 [*] `os` imported but unused
Found 1 error.
[*] 1 fixable with `--fix`.
"""
RSPEC = """Failures:

  1) User validates name
     Failure/Error: expect(user).to be_valid
       expected `#<User>.valid?` to be truthy, got false
     # ./spec/models/user_spec.rb:12:in `block (2 levels) in <top (required)>'

Finished in 0.1 seconds (files took 1 second to load)
3 examples, 1 failure

Failed examples:

rspec ./spec/models/user_spec.rb:10 # User validates name
"""
TSC = """src/app.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'.
src/util.ts(3,1): error TS2304: Cannot find name 'foo'.
"""
ESLINT = """
/work/src/app.ts
  12:5  error    'x' is assigned a value but never used  @typescript-eslint/no-unused-vars
  14:1  warning  Unexpected console statement            no-console

✖ 2 problems (1 error, 1 warning)
"""
RUBOCOP = "app/models/user.rb:3:5: C: Style/StringLiterals: Prefer single-quoted strings.\n"
MYPY = 'calc.py:2: error: Incompatible return value type (got "str", expected "int")  [return-value]\n'


def ats(probs: list[Problem]) -> list[str | None]:
    return [p.at for p in probs]


def test_go_build_and_vet_name_file_line() -> None:
    assert parse("go", GO_BUILD) == [Problem("calc/sub.go:4:13", "undefined: y")]
    assert parse("go", GO_VET) == [Problem("calc/sub.go:4:13", "undefined: y")]


def test_go_test_failures_carry_test_name() -> None:
    probs = parse("gotest", GO_TEST)
    assert probs[0] == Problem("example.com/fx/calc/calc_test.go:7", "TestAdd: Add(1, 2) = -1, want 3")
    assert probs[1] == Problem(None, "TestPanics failed")


def test_pytest_summary_with_locations() -> None:
    probs = parse("pytest", PYTEST)
    assert probs[0] == Problem("test_calc.py:5", "test_add: assert -1 == 3")
    assert probs[1].at == "tests/test_io.py" and "ModuleNotFoundError" in probs[1].msg


def test_ruff_rubocop_mypy_fileline() -> None:
    assert ats(parse("ruff", RUFF)) == ["calc.py:3:8"]
    assert ats(parse("rubocop", RUBOCOP)) == ["app/models/user.rb:3:5"]
    assert ats(parse("mypy", MYPY)) == ["calc.py:2"]


def test_rspec_failed_examples() -> None:
    assert parse("rspec", RSPEC) == [Problem("spec/models/user_spec.rb:10", "User validates name")]


def test_tsc_and_eslint() -> None:
    assert ats(parse("tsc", TSC)) == ["src/app.ts:12:5", "src/util.ts:3:1"]
    (p,) = parse("eslint", ESLINT)
    assert p.at == "/work/src/app.ts:12:5"
    assert p.msg == "'x' is assigned a value but never used (@typescript-eslint/no-unused-vars)"


def test_generic_fallback_is_the_tail() -> None:
    out = "\n".join(f"line {i}" for i in range(100))
    (p,) = parse("generic", out, tail_lines=3)
    assert p == Problem(None, "line 97\nline 98\nline 99")
    (p,) = parse("gotest", "something odd\n", tail_lines=3)  # parser found nothing → tail
    assert p.msg == "something odd"


def test_digest_and_findings_stay_within_budget() -> None:
    many = tuple(Problem(f"pkg/f{i}.go:{i}", "undefined: something quite long " * 3) for i in range(500))
    steps = (
        StepResult("build", "fail", exit_code=1, problems=many),
        StepResult("test", "fail", exit_code=1, problems=many[:3]),
        StepResult("lint", "skip", note="`command -v golangci-lint` failed", when_skipped=True),
        StepResult("vet", "pass", exit_code=0),
    )
    r = VerifyReport(steps, Path("state/verify/R1"), budget_tokens=1200)
    d = r.digest()
    assert not r.passed
    assert len(d) // 4 <= 1200
    assert "pkg/f0.go:0" in d and "more" in d and "! lint skipped" in d and "vet" not in d.split("\n", 1)[1]
    fs = r.findings()
    assert sum(len(f.msg) for f in fs) // 4 <= 1200
    assert all("." not in f.id for f in fs)  # ids must not contain dots (they get subject-qualified)
    assert fs[0].id.startswith("V-build-") and fs[0].at == "pkg/f0.go:0" and fs[0].sev == "blocker"


def test_non_required_failure_is_a_warning_only() -> None:
    lint = StepResult("lint", "fail", required=False, exit_code=1, problems=(Problem(None, "x"),))
    r = VerifyReport((lint,))
    assert r.passed and r.findings() == []
    assert r.digest().startswith("verify passed with warnings")
