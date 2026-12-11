"""Strict Pydantic schemas for deterministic market snapshots and news items."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class RunMetadata(BaseModel):
    run_id: str
    mode: Literal["premarket", "postmarket", "sentinel"] = "premarket"
    trade_date_tst: str = Field(..., description="YYYY-MM-DD in Asia/Taipei")
    generated_at_tst: str = Field(..., description="YYYY-MM-DD HH:MM in Asia/Taipei")
    is_tw_holiday: bool = False
    is_mock: bool = False
    is_llm_degraded: bool = False
    llm_degraded_reason: str = ""


class QuoteSnapshot(BaseModel):
    ticker: str
    name: str
    close: float | None = None
    prev_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    as_of_date: str | None = None
    source: str = "yfinance"
    unit: str = "price"
    tw_linked_group: str | None = None
    flag: str = ""


class TSMADRSnapshot(BaseModel):
    adr_close_usd: float | None = None
    adr_change_pct: float | None = None
    usd_twd: float | None = None
    tw_2330_close: float | None = None
    adr_twd_equivalent: float | None = None
    premium_pct: float | None = None
    note: str = ""


class NewsItem(BaseModel):
    source_id: str
    title: str
    url: str
    source_name: str
    tier: int = 2
    category: str = "general"
    published_at_tst: str
    summary: str = ""
    matched_keywords: list[str] = Field(default_factory=list)


class MarketSnapshot(BaseModel):
    captured_at_tst: str
    us_indices: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    macro_indicators: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    us_tech_bellwethers: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    tw_benchmarks: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    tsm_adr: TSMADRSnapshot = Field(default_factory=TSMADRSnapshot)
    anomaly_flags: list[str] = Field(default_factory=list)
    baseline_tsi_score: int = 15
    baseline_alert_level: Literal["L0", "L1", "L2", "L3", "L4"] = "L0"
    data_status: Literal["HEALTHY", "DEGRADED"] = "HEALTHY"
    data_gaps: list[str] = Field(default_factory=list)
