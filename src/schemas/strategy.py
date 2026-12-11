"""Validated research blueprints and deterministic Taiwan budget results."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

StrategyID = Literal["conservative", "balanced", "aggressive"]
DailyMode = Literal["premarket", "postmarket"]
AssetType = Literal["stock", "etf"]
STRATEGY_IDS = {"conservative", "balanced", "aggressive"}


class _StrategyModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class _FeasibilityComponents(_StrategyModel):
    f1_trend_chips: int = Field(ge=0, le=30)
    f2_valuation_liquidity: int = Field(ge=0, le=25)
    f3_budget_efficiency: int = Field(ge=0, le=25)
    f4_risk_reward: int = Field(ge=0, le=20)
    rationale: str

    def component_sum(self) -> int:
        return (
            self.f1_trend_chips + self.f2_valuation_liquidity
            + self.f3_budget_efficiency + self.f4_risk_reward
        )


class FeasibilityScore(_FeasibilityComponents):
    total_score: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def check_total(self) -> Self:
        if self.total_score != self.component_sum():
            raise ValueError("可行率總分須等於 F1 至 F4 加總")
        return self


class StrategyAllocationBlueprint(_StrategyModel):
    code: str
    ticker: str
    name: str
    asset_type: AssetType
    target_weight_pct: float = Field(ge=0.01, le=100)
    entry_note: str
    stop_loss_pct: float = Field(ge=0.01, le=100)
    take_profit_pct: float = Field(ge=0.01)


class _SingleStrategyFields(_StrategyModel):
    strategy_id: StrategyID
    title: str
    style_label: str
    market_condition_fit: str
    core_thesis: str
    stop_loss_discipline: str
    invalidated_if: str
    allocations: list[StrategyAllocationBlueprint] = Field(min_length=1, max_length=6)


class SingleStrategyBlueprint(_SingleStrategyFields):
    feasibility: FeasibilityScore

    @model_validator(mode="after")
    def check_allocations(self) -> Self:
        if len({allocation.code for allocation in self.allocations}) != len(self.allocations):
            raise ValueError("同一策略的配置標的不得重複")
        if sum(Decimal(str(a.target_weight_pct)) for a in self.allocations) > 100:
            raise ValueError("配置權重合計不得超過 100%")
        return self


class _BudgetStrategyFields(_StrategyModel):
    trade_date_tst: str
    mode: DailyMode
    overall_stance: str


class BudgetStrategyBlueprint(_BudgetStrategyFields):
    strategies: list[SingleStrategyBlueprint] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def check_styles(self) -> Self:
        if {strategy.strategy_id for strategy in self.strategies} != STRATEGY_IDS:
            raise ValueError("須涵蓋穩健、均衡與積極三種策略")
        return self


class _A8DraftModel(BaseModel):
    # Gemini Developer API response_schema rejects additionalProperties (extra="forbid").
    model_config = ConfigDict(allow_inf_nan=False)


class A8FeasibilityDraft(_A8DraftModel):
    f1_trend_chips: int
    f2_valuation_liquidity: int
    f3_budget_efficiency: int
    f4_risk_reward: int
    rationale: str
    total_score: int | None = None

    def component_sum(self) -> int:
        return (
            self.f1_trend_chips + self.f2_valuation_liquidity
            + self.f3_budget_efficiency + self.f4_risk_reward
        )


class A8AllocationDraft(_A8DraftModel):
    code: str
    ticker: str
    name: str
    asset_type: AssetType
    target_weight_pct: float
    entry_note: str
    stop_loss_pct: float
    take_profit_pct: float


class A8SingleStrategyDraft(_A8DraftModel):
    strategy_id: StrategyID
    title: str
    style_label: str
    market_condition_fit: str
    core_thesis: str
    stop_loss_discipline: str
    invalidated_if: str
    allocations: list[A8AllocationDraft]
    feasibility: A8FeasibilityDraft


class A8BudgetStrategyDraft(_A8DraftModel):
    trade_date_tst: str
    mode: DailyMode
    overall_stance: str
    strategies: list[A8SingleStrategyDraft]


class TierPositionSizing(_StrategyModel):
    code: str
    ticker: str
    name: str
    asset_type: AssetType
    unit_price_twd: float = Field(ge=0)
    order_mode: Literal["整張", "零股", "整張+零股", "略過"]
    whole_lots: int = Field(ge=0)
    odd_shares: int = Field(ge=0, lt=1000)
    total_shares: int = Field(ge=0)
    gross_amount_twd: int = Field(ge=0)
    buy_fee_twd: int = Field(ge=0)
    total_cost_twd: int = Field(ge=0)
    est_sell_cost_twd: int = Field(ge=0)
    actual_weight_pct: float = Field(ge=0, le=100)
    stop_loss_price_twd: float = Field(ge=0)
    est_stop_loss_twd: int = Field(ge=0)
    note: str = ""


class TierPlanResult(_StrategyModel):
    tier_key: str
    label: str
    budget_twd: int = Field(gt=0)
    total_invested_twd: int = Field(ge=0)
    total_buy_fee_twd: int = Field(ge=0)
    cash_reserve_twd: int = Field(ge=0)
    utilization_pct: float = Field(ge=0, le=100)
    estimated_max_loss_twd: int = Field(ge=0)
    positions: list[TierPositionSizing]
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_budget(self) -> Self:
        if self.total_invested_twd + self.cash_reserve_twd != self.budget_twd:
            raise ValueError("投入成本與現金保留合計須等於預算")
        return self


class ExpandedStrategyPlan(_StrategyModel):
    blueprint: SingleStrategyBlueprint
    tiers: list[TierPlanResult] = Field(min_length=3, max_length=4)


class BudgetStrategyOutput(_StrategyModel):
    trade_date_tst: str
    mode: DailyMode
    overall_stance: str
    plans: list[ExpandedStrategyPlan] = Field(min_length=3, max_length=3)
    compliance_checked: bool = True
    compliance_notes: list[str] = Field(default_factory=list)
