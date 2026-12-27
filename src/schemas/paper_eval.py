"""纸上策略账本与周度绩效摘要。"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.strategy import AssetType, DailyMode, StrategyID

TSIBand = Literal["L0-L1", "L2", "L3-L4"]
TSI_BANDS: tuple[TSIBand, ...] = ("L0-L1", "L2", "L3-L4")
STRATEGY_LABELS = {"conservative": "穩健", "balanced": "均衡", "aggressive": "積極"}
PAPER_DISCLAIMER = "本報告僅供研究，為紙上模擬績效，非投資建議，亦不代表未來報酬。"


class _PaperModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class PaperAllocation(_PaperModel):
    ticker: str = Field(pattern=r"^[0-9A-Z]+\.(?:TW|TWO)$")
    asset_type: AssetType
    entry_ref_price: float = Field(gt=0)
    target_weight_pct: float = Field(gt=0, le=100)
    stop_loss_pct: float = Field(gt=0, le=100)
    entry_note: str = ""


class PaperEvaluation(_PaperModel):
    status: Literal["PARTIAL_1D", "COMPLETED_5D", "INSUFFICIENT_DATA"]
    as_of_date: date
    evaluated_days: int = Field(ge=0, le=5)
    return_1d_pct: float | None = None
    return_5d_pct: float | None = None
    max_drawdown_5d_pct: float | None = Field(default=None, le=0)
    stop_loss_triggered: bool = False
    stopped_tickers: list[str] = Field(default_factory=list)
    data_gaps: list[str] = Field(default_factory=list)


class PaperLedgerEntry(_PaperModel):
    trade_date_tst: date
    mode: DailyMode
    strategy_id: StrategyID
    tsi_band: TSIBand
    recorded_at: str
    allocations: list[PaperAllocation] = Field(min_length=1)
    tier_weights_pct: dict[str, dict[str, float]] = Field(default_factory=dict)
    evaluation: PaperEvaluation | None = None

    @property
    def entry_id(self) -> str:
        return f"{self.trade_date_tst}:{self.mode}:{self.strategy_id}"


class PaperLedger(_PaperModel):
    version: Literal[1] = 1
    entries: dict[str, PaperLedgerEntry] = Field(default_factory=dict)


class PaperEvalStats(_PaperModel):
    sample_count: int = 0
    completed_5d_count: int = 0
    win_rate_1d_pct: float | None = None
    win_rate_5d_pct: float | None = None
    avg_return_1d_pct: float | None = None
    avg_return_5d_pct: float | None = None
    stop_loss_rate_pct: float | None = None
    avg_max_drawdown_pct: float | None = None
    reward_risk_ratio: float | None = None


class PaperEvalSummary(_PaperModel):
    version: Literal[1] = 1
    as_of_date: date | None = None
    window_start: date | None = None
    week_label: str = ""
    sample_count: int = 0
    completed_5d_count: int = 0
    by_strategy: dict[StrategyID, PaperEvalStats] = Field(default_factory=dict)
    by_tsi_band: dict[TSIBand, PaperEvalStats] = Field(default_factory=dict)
    data_gaps: list[str] = Field(default_factory=list)
    calibration_suggestions: list[str] = Field(default_factory=list)
