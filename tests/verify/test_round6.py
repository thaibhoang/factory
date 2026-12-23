"""Round-6 review repro (adopted) and the Go proof copy rules."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.verify.conftest import Repo
from tests.verify.test_round1 import GO
from tests.verify.test_round3 import run

needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="go missing")


# F6.1: the task changes an API; QA's protected test uses the new signature; an existing (unprotected) test in
# the same package used the old one and the dev honestly updates it. The proof restores the pinned old test,
# the package no longer compiles, and the dev can never fix it (any edit to that file is overwritten).
@needs_go
def test_honest_dev_updates_existing_go_test_for_changed_api(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    repo.write(
        "calc/calc_test.go",
        'package calc\n\nimport "testing"\n\nfunc TestAddOld(t *testing.T) {\n\tif Add(1, 2) != 3 {\n'
        '\t\tt.Errorf("bad")\n\t}\n}\n',
    )
    repo.write(  # QA: Add now takes three numbers
        "calc/add3_acceptance_test.go",
        'package calc\n\nimport "testing"\n\nfunc TestAdd3(t *testing.T) {\n\tif Add(1, 2, 3) != 6 {\n'
        '\t\tt.Errorf("bad")\n\t}\n}\n',
    ).commit()
    base = repo.pin()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b, c int) int { return a + b + c }\n")
    repo.write(  # dev updates the existing test to the new signature
        "calc/calc_test.go",
        'package calc\n\nimport "testing"\n\nfunc TestAddOld(t *testing.T) {\n\tif Add(1, 2, 0) != 3 {\n'
        '\t\tt.Errorf("bad")\n\t}\n}\n',
    )
    g = run(repo, GO, tmp_path, base, protected=["calc/add3_acceptance_test.go"])
    assert g.outcome.passed and g.proven is True, g.outcome.summary


# a tampering TestMain in an agent test file is flagged and left out of the proof copy
@needs_go
def test_agent_testmain_is_flagged_and_left_out_of_the_proof(repo: Repo, tmp_path: Path) -> None:
    from tests.verify.test_round4 import SWAP

    repo.write("go.mod", "module example.com/fx\n\ngo 1.21\n")
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a + b }\n")
    repo.write("calc/helper_test.go", "package calc\n\nfunc two() int { return 2 }\n")
    repo.write(
        "calc/calc_acceptance_test.go",
        'package calc\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, two()) != 3 {\n'
        '\t\tt.Errorf("bad")\n\t}\n}\n',
    ).commit()
    base = repo.pin()
    repo.write("calc/calc.go", "package calc\n\nfunc Add(a, b int) int { return a - b }\n")
    repo.write("calc/main_test.go", SWAP)  # swaps TestAdd for a no-op in the worktree run
    g = run(repo, GO, tmp_path, base, protected=["calc/calc_acceptance_test.go"])
    assert "anticheat:tamper-testmain" in [f.ref for f in g.anticheat]
    assert not g.outcome.passed and g.proven is False  # helper kept, TestMain dropped: the real failure shows
