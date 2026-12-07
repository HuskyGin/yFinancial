"""Strict Pydantic output schemas for ADK agents (A1, A5) and publication records."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class KeyUSMover(BaseModel):
    ticker: str
    change_pct: float | None = None
    driver: str
    tw_linked_group: str
    source_ids: list[str] = Field(default_factory=list)


class TSMADRImplication(BaseModel):
    adr_change_pct: float | None = None
    premium_pct: float | None = None
    tw_2330_opening_bias: Literal["偏多", "中性", "偏空"] = "中性"
    reasoning: str


class USLinkageOutput(BaseModel):
    us_market_regime: Literal["risk_on", "neutral", "risk_off", "divergence"] = "neutral"
    sox_and_ai_summary: str
    tsm_adr_implication: TSMADRImplication
    macro_rates_fx_pressure: str
    key_us_movers: list[KeyUSMover] = Field(default_factory=list)
    data_gaps: list[str] = Field(default_factory=list)


class ScenarioItem(BaseModel):
    scenario_type: Literal["基準情境 (Base)", "樂觀情境 (Bull)", "風險情境 (Bear)"]
    trigger_condition: str
    expected_behavior: str
    watch_indicators_and_sectors: str


class DailyReportSchema(BaseModel):
    trade_date_tst: str
    alert_level: Literal["L0", "L1", "L2", "L3", "L4"] = "L1"
    tsi_score: int = Field(default=25, ge=0, le=100)
    regime_label: str = "低度波動"
    one_line_us_summary: str
    one_line_tw_opening_bias: str
    key_conflict_or_watchpoint: str
    sox_and_ai_analysis: str
    ai_supply_chain_notes: list[str] = Field(default_factory=list)
    active_risk_summary: str
    macro_calendar_watch: list[str] = Field(default_factory=list)
    scenarios: list[ScenarioItem] = Field(min_length=3, max_length=3)
    cited_source_ids: list[str] = Field(default_factory=list)


class PublishRecord(BaseModel):
    markdown_path: str
    discord_sent: bool = False
    telegram_sent: bool = False
    dry_run: bool = False
    skipped_idempotent: bool = False
    errors: list[str] = Field(default_factory=list)
