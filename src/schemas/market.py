"""Strict Pydantic schemas for deterministic market snapshots and news items."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class RunMetadata(BaseModel):
    run_id: str
    mode: Literal["premarket", "postmarket", "sentinel", "weekly_eval"] = "premarket"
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
    prev_as_of_date: str | None = None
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


class RSSHealth(BaseModel):
    status: Literal["HEALTHY", "PARTIAL", "FAILED"]
    total_feeds: int = 0
    succeeded_feeds: int = 0
    failed_feeds: list[str] = Field(default_factory=list)
    last_success_at: str | None = None


class RSSCollection(BaseModel):
    news: list[NewsItem] = Field(default_factory=list)
    health: RSSHealth


class TWInstitutionalFlow(BaseModel):
    trade_date: str | None = None
    foreign_net_bn: float | None = None
    trust_net_bn: float | None = None
    dealer_net_bn: float | None = None
    total_net_bn: float | None = None
    foreign_streak_days: int = 0
    trust_streak_days: int = 0
    source: str = "TWSE"


class TWMarginSnapshot(BaseModel):
    trade_date: str | None = None
    margin_balance_bn: float | None = None
    margin_change_bn: float | None = None
    short_balance_shares: int | None = None
    short_change_shares: int | None = None
    source: str = "TWSE"


class TWFuturesSnapshot(BaseModel):
    trade_date: str | None = None
    foreign_tx_net_oi: int | None = None
    foreign_tx_oi_change: int | None = None
    source: str = "TAIFEX"


class MOPSAnnouncement(BaseModel):
    code: str
    company: str
    subject: str
    date_tst: str
    category: str = "重訊"


class TXNightSessionSnapshot(BaseModel):
    contract: str = ""
    close: float | None = None
    ref_price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    as_of_date: str | None = Field(default=None, description="YYYY-MM-DD night session reference date (TAIFEX CDate / OpenAPI Date)")
    quote_time_tst: str | None = Field(default=None, description="HH:MM:SS in Asia/Taipei if provided by exchange")
    session_status: str | None = None
    source: str = "TAIFEX MIS"


class TWMarketSnapshot(BaseModel):
    tx_night: TXNightSessionSnapshot | None = None
    tx_night_unavailable_reason: str | None = None
    as_of_date: str | None = None
    taiex_turnover_bn: float | None = None
    taiex_index: QuoteSnapshot | None = None
    otc_index: QuoteSnapshot | None = None
    otc_institutional_net_shares: dict[str, int] = Field(default_factory=dict)
    institutional: TWInstitutionalFlow = Field(default_factory=TWInstitutionalFlow)
    margin: TWMarginSnapshot = Field(default_factory=TWMarginSnapshot)
    futures: TWFuturesSnapshot = Field(default_factory=TWFuturesSnapshot)
    ai_supply_chain: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    core_etfs: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    mops_highlights: list[MOPSAnnouncement] = Field(default_factory=list)
    data_gaps: list[str] = Field(default_factory=list)


class MarketSnapshot(BaseModel):
    captured_at_tst: str
    us_indices: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    macro_indicators: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    us_tech_bellwethers: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    tw_benchmarks: dict[str, QuoteSnapshot] = Field(default_factory=dict)
    tsm_adr: TSMADRSnapshot = Field(default_factory=TSMADRSnapshot)
    anomaly_flags: list[str] = Field(default_factory=list)
    baseline_tsi_score: int | None = None
    baseline_alert_level: Literal["L0", "L1", "L2", "L3", "L4"] | None = None
    data_status: Literal["HEALTHY", "DEGRADED", "UNASSESSABLE"] = "UNASSESSABLE"
    data_gaps: list[str] = Field(default_factory=list)
    rss_health: RSSHealth | None = None
    tw_market: TWMarketSnapshot = Field(default_factory=TWMarketSnapshot)
