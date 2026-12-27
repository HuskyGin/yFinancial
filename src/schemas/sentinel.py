"""市场动荡哨兵的评估、警讯及持久状态。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

AlertLevel = Literal["L0", "L1", "L2", "L3", "L4"]
AlertCategory = Literal["貨幣總經", "關稅管制", "地緣政治", "AI敘事反轉", "流動性危機", "跨市場波動"]
VerificationStatus = Literal["官方公告", "多方權威確認", "單一媒體報導", "市場傳聞-未證實"]
ModelTier = Literal["rule", "flash", "pro"]


class TSIBreakdown(BaseModel):
    d1_market_pricing: int = Field(default=0, ge=0, le=30)
    d2_systemic_impact: int = Field(default=0, ge=0, le=25)
    d3_tw_ai_directness: int = Field(default=0, ge=0, le=20)
    d4_source_credibility: int = Field(default=0, ge=0, le=15)
    d5_surprise_factor: int = Field(default=0, ge=0, le=10)


class SentinelAssessmentDraft(BaseModel):
    headline: str
    event_slug: str
    category: AlertCategory
    verification_status: VerificationStatus
    tsi_breakdown: TSIBreakdown
    market_pricing_confirmation: str
    verified_fact_summary: str
    step1_global: str
    step2_us_tech_fx: str
    step3_tw_impact: str
    watch_metrics_24h: list[str] = Field(default_factory=list)
    hedge_and_response_notes: list[str] = Field(default_factory=list)
    cited_source_ids: list[str] = Field(default_factory=list)


class SentinelAlertSchema(SentinelAssessmentDraft):
    detected_at_tst: str
    trade_date_tst: str
    event_fingerprint: str
    tsi_score: int = Field(ge=0, le=100)
    alert_level: AlertLevel
    regime_label: str
    trigger_push_alert: bool = False
    is_rumor_capped: bool = False
    is_escalation_update: bool = False
    escalation_reason: str = ""
    model_tier_used: ModelTier = "rule"


class PrefilterResult(BaseModel):
    triggered: bool
    reasons: list[str] = Field(default_factory=list)
    market_anomaly_flags: list[str] = Field(default_factory=list)
    matched_news_ids: list[str] = Field(default_factory=list)
    objective_d1_score: int = Field(default=0, ge=0, le=30)


CooldownAction = Literal[
    "BELOW_THRESHOLD", "PUSH", "ESCALATED_PUSH", "SUPPRESSED_COOLDOWN", "SUPPRESSED_DAILY_CAP",
]


class CooldownDecision(BaseModel):
    action: CooldownAction
    should_push: bool
    is_escalation: bool = False
    reason: str


class AlertSeenEvent(BaseModel):
    event_fingerprint: str
    first_seen_at_tst: datetime
    last_pushed_at_tst: datetime
    last_alert_level: Literal["L3", "L4"]
    last_tsi_score: int = Field(ge=60, le=100)
    last_verification_status: VerificationStatus
    push_count: int = Field(ge=1)
    last_report_path: str


class AlertsSeenState(BaseModel):
    version: Literal[1] = 1
    events: dict[str, AlertSeenEvent] = Field(default_factory=dict)
    daily_push_counts: dict[str, int] = Field(default_factory=dict)
