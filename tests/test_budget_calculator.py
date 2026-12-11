"""Regression coverage for cash budgets, sizing, and strategy validation."""

import pytest
from pydantic import ValidationError

from src.agents.daily_team import run_rule_based_daily_team
from src.calculators.budget_calculator import (
    ComplianceViolationError,
    build_allowed_tw_universe,
    calc_buy_fee,
    calc_sell_cost,
    expand_budget_strategies,
    size_single_tier,
)
from src.collectors.market_data import build_mock_snapshot
from src.config_loader import load_settings
from src.schemas.market import RunMetadata
from src.schemas.strategy import BudgetStrategyBlueprint, FeasibilityScore


@pytest.fixture
def inputs():
    settings = load_settings()
    date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, date)
    meta = RunMetadata(run_id="budget", trade_date_tst=date, generated_at_tst=f"{date} 07:20")
    baseline = run_rule_based_daily_team(settings, meta, snapshot, []).strategy_output
    blueprint = BudgetStrategyBlueprint(
        trade_date_tst=date, mode="premarket", overall_stance=baseline.overall_stance,
        strategies=[plan.blueprint for plan in baseline.plans],
    )
    return settings, snapshot, blueprint


def test_budget_and_cash_invariants_across_default_and_custom_tiers(inputs):
    settings, snapshot, blueprint = inputs
    outputs = expand_budget_strategies(blueprint, settings, snapshot, 50_000)
    for plan in outputs.plans:
        assert [tier.budget_twd for tier in plan.tiers] == [30_000, 200_000, 1_000_000, 50_000]
        for tier in plan.tiers:
            assert 0 < tier.total_invested_twd <= tier.budget_twd
            assert tier.cash_reserve_twd == tier.budget_twd - tier.total_invested_twd
            assert tier.total_invested_twd == sum(p.gross_amount_twd + p.buy_fee_twd for p in tier.positions)
            assert tier.total_buy_fee_twd == sum(p.buy_fee_twd for p in tier.positions)
            assert all(p.total_shares == p.whole_lots * 1000 + p.odd_shares for p in tier.positions)


def test_odd_whole_and_mixed_sizing_with_costs(inputs):
    settings, snapshot, blueprint = inputs
    universe = build_allowed_tw_universe(settings, snapshot)
    universe["2330"]["price"] = 1050.0
    balanced = blueprint.strategies[1]
    tsm = next(a for a in balanced.allocations if a.code == "2330")
    plan = balanced.model_copy(update={"allocations": [tsm.model_copy(update={"target_weight_pct": 50.0})]})
    fees = settings.budget_tiers["fees"]
    small = size_single_tier(plan, 30_000, "test", "測試", 2, 5000, True, universe, fees)
    assert small.positions[0].order_mode == "零股"
    assert small.positions[0].odd_shares == 14
    assert small.positions[0].buy_fee_twd == 21
    million = size_single_tier(plan, 1_000_000, "test", "測試", 2, 5000, True, universe, fees)
    assert million.positions[0].whole_lots == 0

    universe["2330"]["price"] = 300.0
    large = size_single_tier(plan, 1_000_000, "test", "測試", 2, 5000, True, universe, fees)
    assert large.positions[0].order_mode == "整張+零股"
    assert large.positions[0].whole_lots == 1
    assert large.positions[0].odd_shares > 0
    assert large.positions[0].est_stop_loss_twd == round(large.positions[0].gross_amount_twd * 0.07)
    whole = size_single_tier(plan, 1_000_000, "test", "測試", 2, 5000, False, universe, fees)
    assert whole.positions[0].order_mode == "整張"
    assert whole.positions[0].odd_shares == 0


def test_fees_and_sell_taxes_from_config(inputs):
    settings, _, _ = inputs
    fees = settings.budget_tiers["fees"]
    assert calc_buy_fee(1000, True, fees) == 20
    assert calc_buy_fee(100, False, fees) == 1
    assert calc_buy_fee(100_000, True, fees) == 143
    assert calc_sell_cost(100_000, "stock", True, fees) == 443
    assert calc_sell_cost(100_000, "etf", True, fees) == 243


@pytest.mark.parametrize("term", ["融資", "當沖", "正二", "權證", "臺 指 期"])
def test_forbidden_items_are_blocked(inputs, term):
    settings, snapshot, blueprint = inputs
    blueprint.strategies[0].allocations[0].entry_note = f"試算 {term}"
    with pytest.raises(ComplianceViolationError):
        expand_budget_strategies(blueprint, settings, snapshot)


def test_ticker_and_type_must_match_canonical_identity(inputs):
    settings, snapshot, blueprint = inputs
    blueprint.strategies[0].allocations[0].ticker = "9999.TW"
    with pytest.raises(ComplianceViolationError, match="白名單"):
        expand_budget_strategies(blueprint, settings, snapshot)


def test_feasibility_total_is_validated_and_recomputed(inputs):
    settings, snapshot, blueprint = inputs
    source = blueprint.strategies[0].feasibility
    expected = source.component_sum()
    with pytest.raises(ValidationError):
        FeasibilityScore.model_validate({**source.model_dump(), "total_score": 0})
    source.total_score = 0
    outputs = expand_budget_strategies(blueprint, settings, snapshot)
    assert outputs.plans[0].blueprint.feasibility.total_score == expected
    assert source.total_score == 0


def test_unavailable_and_too_small_allocations_stay_in_cash(inputs):
    settings, snapshot, blueprint = inputs
    for quote in snapshot.tw_market.core_etfs.values():
        quote.close = None
    universe = build_allowed_tw_universe(settings, snapshot)
    tier = size_single_tier(
        blueprint.strategies[0], 1000, "custom", "自訂預算", 2, 5000, True,
        universe, settings.budget_tiers["fees"],
    )
    assert tier.cash_reserve_twd == 1000
    assert all(position.order_mode == "略過" for position in tier.positions)
    assert len(tier.warnings) == 3
