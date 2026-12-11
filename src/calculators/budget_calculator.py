"""Cash-only allocation sizing with conservative integer TWD settlement."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

from src.config_loader import AppSettings
from src.schemas.market import MarketSnapshot
from src.schemas.strategy import (
    BudgetStrategyBlueprint,
    BudgetStrategyOutput,
    ExpandedStrategyPlan,
    FeasibilityScore,
    SingleStrategyBlueprint,
    TierPlanResult,
    TierPositionSizing,
)

LOT_SHARES = 1000


class ComplianceViolationError(ValueError):
    """A blueprint contains banned language or an unapproved security."""


def build_allowed_tw_universe(
    settings: AppSettings, snapshot: MarketSnapshot
) -> dict[str, dict[str, Any]]:
    """Return canonical watchlist identities with available Taiwan close prices."""
    universe: dict[str, dict[str, Any]] = {}
    quotes = (
        snapshot.tw_market.ai_supply_chain,
        snapshot.tw_market.core_etfs,
        snapshot.tw_benchmarks,
    )
    for group in ("tw_benchmarks", "tw_ai_supply_chain", "tw_core_etfs"):
        for item in settings.watchlist.get(group, []):
            ticker = item["ticker"]
            if not ticker.endswith((".TW", ".TWO")):
                continue
            code = item.get("code", ticker.split(".")[0])
            price = None
            for bucket in quotes:
                quote = bucket.get(ticker) or bucket.get(code)
                if quote and quote.close is not None and math.isfinite(quote.close) and quote.close > 0:
                    price = quote.close
                    break
            universe[code] = {
                "ticker": ticker,
                "name": item["name"],
                "asset_type": "etf" if group == "tw_core_etfs" else "stock",
                "price": price,
            }
    return universe


def _normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split()).replace("臺", "台")


def _blueprint_text(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _blueprint_text(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _blueprint_text(item)


def validate_compliance(blueprint: BudgetStrategyBlueprint, settings: AppSettings) -> list[str]:
    passages = [_normalized(text) for text in _blueprint_text(blueprint.model_dump())]
    for term in settings.budget_tiers["forbidden_instruments"]:
        normalized = _normalized(term)
        if normalized and any(normalized in text for text in passages):
            raise ComplianceViolationError(f"策略含有禁止用語或商品：{term}")
    for phrase in ("保證獲利", "穩賺不賠", "必漲", "立即買進", "立即賣出"):
        if any(phrase in text for text in passages):
            raise ComplianceViolationError("策略含有獲利保證或交易指令")
    return ["策略標的與敘述已通過現股及 ETF 白名單檢查。"]


def calc_buy_fee(gross_amount: int, is_whole_lot_only: bool, fees_cfg: dict) -> int:
    if gross_amount <= 0:
        return 0
    minimum = "min_fee_whole_lot_twd" if is_whole_lot_only else "min_fee_odd_lot_twd"
    rate = Decimal(str(fees_cfg["commission_rate"]))
    return max(fees_cfg[minimum], math.ceil(gross_amount * rate))


def calc_sell_cost(
    gross_amount: int, asset_type: str, is_whole_lot_only: bool, fees_cfg: dict
) -> int:
    rate_key = "stock_sell_tax_rate" if asset_type == "stock" else "etf_sell_tax_rate"
    tax = math.ceil(gross_amount * Decimal(str(fees_cfg[rate_key])))
    return calc_buy_fee(gross_amount, is_whole_lot_only, fees_cfg) + tax


def _order_costs(price: Decimal, shares: int, fees_cfg: dict) -> tuple[int, int]:
    lots, odd = divmod(shares, LOT_SHARES)
    whole_gross = math.ceil(price * lots * LOT_SHARES)
    odd_gross = math.ceil(price * odd)
    fee = calc_buy_fee(whole_gross, True, fees_cfg) + calc_buy_fee(odd_gross, False, fees_cfg)
    return whole_gross + odd_gross, fee


def _largest_affordable_order(
    price: Decimal, cash: int, fees_cfg: dict, low: int, high: int, step: int,
) -> int:
    while low < high:
        middle = (low + high + 1) // 2
        gross, fee = _order_costs(price, middle * step, fees_cfg)
        if gross + fee <= cash:
            low = middle
        else:
            high = middle - 1
    return low * step


def _affordable_shares(price: Decimal, cash: int, allow_odd_lot: bool, fees_cfg: dict) -> int:
    gross_limit = int(cash / price)
    whole_shares = _largest_affordable_order(
        price, cash, fees_cfg, 0, gross_limit // LOT_SHARES, LOT_SHARES,
    )
    if not allow_odd_lot:
        return whole_shares
    # Within one lot, order costs are monotone. At a lot boundary, the odd-lot
    # fee disappears, so searching across lot boundaries can miss a valid lot.
    return _largest_affordable_order(
        price, cash, fees_cfg, whole_shares, min(whole_shares + LOT_SHARES - 1, gross_limit), 1,
    )


def size_single_tier(
    strategy: SingleStrategyBlueprint,
    budget_twd: int,
    tier_key: str,
    label: str,
    max_positions: int,
    min_order_twd: int,
    allow_odd_lot: bool,
    universe: dict,
    fees_cfg: dict,
) -> TierPlanResult:
    ranked = sorted(strategy.allocations, key=lambda row: -row.target_weight_pct)
    kept = ranked[:max_positions]
    weights = [Decimal(str(item.target_weight_pct)) for item in kept]
    total_weight = sum(Decimal(str(item.target_weight_pct)) for item in ranked)
    kept_weight = sum(weights)
    warnings = []
    if len(kept) < len(ranked):
        warnings.append(f"此級距最多 {max_positions} 檔，依權重保留配置並維持原現金比重。")

    positions = []
    spent = 0
    for allocation, weight in zip(kept, weights):
        item = universe.get(allocation.code, {})
        price = Decimal(str(item.get("price") or 0))
        cash = min(int(budget_twd * total_weight * weight / kept_weight / 100), budget_twd - spent)
        asset_type = item.get("asset_type", allocation.asset_type)
        shares = gross = buy_fee = 0
        note = allocation.entry_note
        reason = ""
        if not price.is_finite() or price <= 0:
            price = Decimal(0)
            reason = "缺少有效報價，保留現金"
        elif cash < min_order_twd:
            reason = f"配置額低於最低試算金額 {min_order_twd:,} 元"
        else:
            shares = _affordable_shares(price, cash, allow_odd_lot, fees_cfg)
            gross, buy_fee = _order_costs(price, shares, fees_cfg)
            if not shares:
                reason = "配置額不足最小交易單位與手續費"
            elif gross + buy_fee < min_order_twd:
                reason = f"可配置金額低於最低試算金額 {min_order_twd:,} 元"
                shares = gross = buy_fee = 0

        if reason:
            warnings.append(f"{allocation.code}：{reason}。")
            note = reason
        lots, odd = divmod(shares, LOT_SHARES)
        if lots and odd:
            order_mode = "整張+零股"
        elif lots:
            order_mode = "整張"
        else:
            order_mode = "零股" if odd else "略過"
        sell_cost = (
            calc_sell_cost(math.ceil(price * lots * LOT_SHARES), asset_type, True, fees_cfg)
            + calc_sell_cost(math.ceil(price * odd), asset_type, False, fees_cfg)
        )
        stop_pct = Decimal(str(allocation.stop_loss_pct)) / 100
        total_cost = gross + buy_fee
        spent += total_cost
        positions.append(TierPositionSizing(
            code=allocation.code,
            ticker=item.get("ticker", allocation.ticker),
            name=item.get("name", allocation.name),
            asset_type=asset_type,
            unit_price_twd=float(price),
            order_mode=order_mode,
            whole_lots=lots,
            odd_shares=odd,
            total_shares=shares,
            gross_amount_twd=gross,
            buy_fee_twd=buy_fee,
            total_cost_twd=total_cost,
            est_sell_cost_twd=sell_cost,
            actual_weight_pct=round(100 * total_cost / budget_twd, 2),
            stop_loss_price_twd=float(round(price * (1 - stop_pct), 2)),
            est_stop_loss_twd=round(gross * stop_pct),
            note=note,
        ))

    return TierPlanResult(
        tier_key=tier_key,
        label=label,
        budget_twd=budget_twd,
        total_invested_twd=spent,
        total_buy_fee_twd=sum(p.buy_fee_twd for p in positions),
        cash_reserve_twd=budget_twd - spent,
        utilization_pct=round(100 * spent / budget_twd, 2),
        estimated_max_loss_twd=sum(p.est_stop_loss_twd for p in positions),
        positions=positions,
        warnings=warnings,
    )


def expand_budget_strategies(
    blueprint: BudgetStrategyBlueprint,
    settings: AppSettings,
    snapshot: MarketSnapshot,
    custom_budget_twd: int | None = None,
) -> BudgetStrategyOutput:
    cfg = settings.budget_tiers
    notes = validate_compliance(blueprint, settings)
    universe = build_allowed_tw_universe(settings, snapshot)
    tiers = {key: cfg["tiers"][key] for key in ("tier_30k", "tier_200k", "tier_1000k")}
    if custom_budget_twd is not None:
        if custom_budget_twd <= 0:
            raise ValueError("自訂預算須大於 0 元")
        base = tiers["tier_30k"]
        for tier in tiers.values():
            if tier["budget_twd"] <= custom_budget_twd:
                base = tier
        tiers["custom"] = {**base, "label": "自訂預算", "budget_twd": custom_budget_twd}

    plans = []
    for strategy in blueprint.strategies:
        for allocation in strategy.allocations:
            item = universe.get(allocation.code)
            if item is None or (allocation.ticker, allocation.name, allocation.asset_type) != (
                item["ticker"], item["name"], item["asset_type"],
            ):
                raise ComplianceViolationError(f"配置標的未通過代號、名稱與類型白名單檢查（{strategy.strategy_id}）。")
        score = FeasibilityScore.model_validate({
            **strategy.feasibility.model_dump(),
            "total_score": strategy.feasibility.component_sum(),
        })
        validated = SingleStrategyBlueprint.model_validate({
            **strategy.model_dump(), "feasibility": score.model_dump(),
        })
        plans.append(ExpandedStrategyPlan(
            blueprint=validated,
            tiers=[
                size_single_tier(validated, tier_key=key, universe=universe, fees_cfg=cfg["fees"], **tier)
                for key, tier in tiers.items()
            ],
        ))
    return BudgetStrategyOutput(
        trade_date_tst=blueprint.trade_date_tst,
        mode=blueprint.mode,
        overall_stance=blueprint.overall_stance,
        plans=plans,
        compliance_notes=notes,
    )
