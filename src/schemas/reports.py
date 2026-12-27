"""Strict Pydantic output schemas for ADK agents (A1, A5) and publication records."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from src.schemas.market import MarketSnapshot, RunMetadata
from src.schemas.paper_eval import PaperEvalSummary
from src.schemas.sentinel import SentinelAlertSchema
from src.schemas.strategy import BudgetStrategyOutput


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


class TWChipsOutput(BaseModel):
    chips_regime: Literal["外資偏多", "土洋對作", "法人中性", "法人偏空"]
    institutional_summary: str
    futures_oi_assessment: str
    margin_retail_sentiment: str
    otc_vs_taiex_breadth: str
    key_chip_signals: list[str]
    data_gaps: list[str] = Field(default_factory=list)


class SubsectorStrength(BaseModel):
    subsector: str
    leaders: list[str]
    laggards: list[str]
    momentum_bias: Literal["強勢", "分歧", "偏弱"]
    driver_note: str


class SupplyChainOutput(BaseModel):
    ai_chain_regime: Literal["全面走強", "族群輪動", "高檔分歧", "集體承壓"]
    core_theme_summary: str
    subsector_breakdown: list[SubsectorStrength]
    mops_catalysts: list[str]
    watch_stocks: list[str]
    data_gaps: list[str] = Field(default_factory=list)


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
    mode: Literal["premarket", "postmarket"] = "premarket"
    tw_chips_summary: str = ""
    supply_chain_summary: str = ""
    next_day_watchpoints: list[str] = Field(default_factory=list)


class SemanticAuditIssue(BaseModel):
    category: Literal[
        "DATE_MISMATCH",
        "UNVERIFIED_RUMOR_AS_FACT",
        "COMPLIANCE_TONE",
        "NUMERICAL_INCONSISTENCY",
        "UNGROUNDED_CLAIM",
    ]
    severity: Literal["CRITICAL", "WARNING"] = "CRITICAL"
    field_path: str
    excerpt: str
    reason: str
    suggested_fix: str


class FactCheckAuditOutput(BaseModel):
    passed: bool
    summary: str
    issues: list[SemanticAuditIssue] = Field(default_factory=list)
    revision_instructions: str = ""


class AuditFinding(BaseModel):
    code: str
    severity: Literal["CRITICAL", "WARNING"] = "CRITICAL"
    source: Literal["deterministic", "semantic"] = "deterministic"
    field_path: str
    message: str
    expected: str | None = None
    actual: str | None = None


AuditStatus = Literal["PASSED_R1", "PASSED_R2", "DETERMINISTIC_ONLY", "DEGRADED_FALLBACK"]


class AuditSummary(BaseModel):
    status: AuditStatus
    rounds_executed: int = Field(default=1, ge=0, le=2)
    deterministic_passed: bool = True
    semantic_audit_executed: bool = False
    semantic_passed: bool | None = None
    findings: list[AuditFinding] = Field(default_factory=list)
    remediated_fields: list[str] = Field(default_factory=list)
    badge_text: str = ""


class NotificationPayload(BaseModel):
    run_meta: RunMetadata
    snapshot: MarketSnapshot
    report: DailyReportSchema | None = None
    alert: SentinelAlertSchema | None = None
    strategy_output: BudgetStrategyOutput | None = None
    weekly_eval: PaperEvalSummary | None = None
    relative_report_path: str
    report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class NotificationResult(BaseModel):
    status: Literal["skipped", "sent", "partial", "failed"] = "skipped"
    discord_sent: bool = False
    telegram_sent: bool = False
    skip_reason: str | None = None
    errors: list[str] = Field(default_factory=list)


class PublishRecord(NotificationResult):
    markdown_path: str
    dry_run: bool = False
    skipped_idempotent: bool = False
    notification_payload_path: str | None = None
