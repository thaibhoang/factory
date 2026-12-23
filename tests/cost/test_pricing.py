from __future__ import annotations

from pathlib import Path

import pytest

from factory.config import ConfigError
from factory.cost.config import CostConfig, Price
from factory.cost.pricing import cost_of, drifted, effective_cost, price_for
from factory.models import AgentRequest, AgentResult, Usage
from factory.store.cost import CostRepo
from tests.cost.helpers import build, kinds, turn
from tests.fakes import make_config
from tests.helpers import ho, stage_job


def test_price_lookup_exact_then_longest_contained_key() -> None:
    table = {"sonnet": Price(input=3, output=15), "sonnet-5": Price(input=4, output=20)}
    assert price_for("sonnet", table) == table["sonnet"]
    assert price_for("claude-sonnet-5-6", table) == table["sonnet-5"]
    assert price_for("claude-SONNET-4-5", table) == table["sonnet"]
    assert price_for("gpt-x", table) is None


def test_cost_of_uses_all_four_token_kinds() -> None:
    p = {"m": Price(input=3, output=15, cache_read=0.3, cache_write=3.75)}
    u = Usage(
        input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=2_000_000, cache_write_tokens=0
    )
    assert cost_of(u, "m", p) == pytest.approx(3 + 1.5 + 0.6)
    assert cost_of(u, "other", p) is None


def test_effective_cost_prefers_reported_unless_estimated() -> None:
    assert effective_cost(1.0, 2.0, estimated=False) == 1.0
    assert effective_cost(0.0, 2.0, estimated=False) == 2.0
    assert effective_cost(0.0, 2.0, estimated=True) == 2.0
    assert effective_cost(0.0, None, estimated=True) == 0.0
    assert drifted(1.0, 1.06, 0.05) and not drifted(1.0, 1.04, 0.05) and not drifted(0.0, 1.0, 0.05)


def test_defaults_merge_user_pricing_and_validate_tz(tmp_path: Path) -> None:
    c = CostConfig.model_validate({"pricing": {"mymodel": {"input": 1, "output": 2}}})
    assert {"opus", "sonnet", "haiku", "mymodel"} <= set(c.pricing)
    with pytest.raises(ConfigError, match="time zone"):
        make_config(tmp_path, plugins=["factory.cost"], cost={"tz": "Mars/Base"})


def test_run_cost_recorded_and_drift_event(tmp_path: Path) -> None:
    orch, s, runner = build(tmp_path)
    # sonnet: 1M input = $3.00 computed, runner reports $2.00 → drift > 5%
    runner.add("dev", turn("T-001-01", "dev", "gate_code", "ready_for_review", 2.0, input_tokens=1_000_000))
    runner.add("dev", turn("T-001-02", "dev", "gate_code", "ready_for_review", 3.05, input_tokens=1_000_000))
    r1 = orch.run_stage(stage_job("T-001-01", "dev"))
    r2 = orch.run_stage(stage_job("T-001-02", "dev"))
    repo = CostRepo(s.store.db)
    c1 = repo.get(r1.run_id)
    assert c1 is not None and c1.reported_usd == 2.0 and c1.computed_usd == pytest.approx(3.0)
    assert c1.cost_usd == 2.0 and c1.feature == "FEAT-001" and c1.day == "2026-01-01"
    drift = kinds(s, "cost.drift")
    assert drift == [{"reported": 2.0, "computed": 3.0, "model": "sonnet"}]  # 1.6% on run 2: no event
    assert repo.get(r2.run_id) is not None


class EstimatingRunner:
    """A run without a `result` event: usage summed from messages, no total_cost_usd."""

    def run(self, req: AgentRequest, on_stream: object = None) -> AgentResult:
        return AgentResult(
            status="ok",
            final_text=ho(req.subject, req.role, "gate_code", "ready_for_review"),
            usage=Usage(output_tokens=100_000),
            usage_estimated=True,
            model="claude-haiku-4-5",
        )


def test_estimated_usage_is_priced_from_tokens(tmp_path: Path) -> None:
    orch, s, _ = build(tmp_path, runner=EstimatingRunner())
    res = orch.run_stage(stage_job("T-001-01", "dev"))
    c = CostRepo(s.store.db).get(res.run_id)
    assert c is not None and c.model == "claude-haiku-4-5" and c.cost_usd == pytest.approx(0.5)
