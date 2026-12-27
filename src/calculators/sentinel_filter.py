"""零 Token 初筛、确定性 TSI 核对与规则评估。"""

import re
from collections.abc import Iterable
from typing import Any

from src.calculators.fact_checker import _SOURCE_ID, _has_compliance_promise
from src.calculators.market_metrics import detect_anomaly_flags
from src.calculators.sentinel_state import build_event_fingerprint, normalize_event_slug
from src.schemas.market import MarketSnapshot, NewsItem, RunMetadata
from src.schemas.sentinel import (
    AlertCategory, AlertLevel, ModelTier, PrefilterResult, SentinelAlertSchema,
    SentinelAssessmentDraft, TSIBreakdown, VerificationStatus,
)

_RUMOR = "市場傳聞-未證實"
_RUMOR_TAG = "[市場傳聞-待查證]"
_NEUTRAL = "資訊仍待核實，請持續觀察市場變化。"
_LEVELS: tuple[tuple[int, AlertLevel, str], ...] = (
    (80, "L4", "極端系統性衝擊"),
    (60, "L3", "高度動盪"),
    (40, "L2", "中度警戒"),
    (20, "L1", "低度波動"),
    (0, "L0", "平靜"),
)

# 主导事件类型同时提供稳定指纹及三步传导假设。
_TRANSMISSION: dict[str, tuple[AlertCategory, str, str, str, str]] = {
    "chip-trade-controls": ("關稅管制", "tariff|export control|sanction|關稅|出口管制|禁令",
        "留意費半及半導體設備股的風險定價。",
        "觀察 TSM ADR 與 NVDA 是否同步重估。",
        "觀察晶圓代工、先進封裝與 AI 伺服器供應鏈的跳空與外資流向。"),
    "yen-carry-unwind": ("貨幣總經", "boj|carry trade|日圓|日本央行",
        "留意美元兌日圓及 VIX 是否反映套利平倉。",
        "觀察全球套利部位縮減是否波及流動性較佳的科技股。",
        "觀察外資是否減少台積電等權值股曝險。"),
    "energy-geopolitical-risk": ("地緣政治", "taiwan strait|middle east|hormuz|oil|台海|中東|原油|地緣",
        "觀察原油、美債與黃金是否出現避險重新定價。",
        "觀察能源成本與風險偏好對美股科技和美元的傳導。",
        "觀察台股風險溢價與外資部位，並比較電信、航運及能源的相對變化。"),
    "liquidity-stress": ("流動性危機", "bank failure|bank run|liquidity|bank collapse|倒閉|流動性|擠兌",
        "追蹤融資利差、波動率與避險資金流向。",
        "觀察美元資金壓力是否擴及科技資產。",
        "觀察外資現貨與期貨部位是否同步縮減。"),
    "ai-demand-repricing": ("AI敘事反轉", "capex|guidance|misses|資本支出|砍單|暴雷|展望",
        "追蹤雲端巨頭與 AI 指標股的預期修正。",
        "觀察 AI 硬體、半導體與大盤之間的估值變化。",
        "比較台股伺服器 ODM、散熱、CCL 與矽光子族群的籌碼變化。"),
    "rates-inflation-shock": ("貨幣總經", "fed|powell|cpi|inflation|rate hike|rate cut|聯準會|通膨|升息|降息",
        "追蹤美債殖利率與美元對通膨及利率路徑的定價。",
        "觀察那斯達克與高估值成長股的折現率壓力。",
        "追蹤台幣、外資流向及權值電子估值變化。"),
    "cross-market-volatility": ("跨市場波動", "",
        "觀察股債匯與波動率是否延續異常。",
        "觀察科技指數與匯率是否呈現一致訊號。",
        "追蹤台股權值與 AI 供應鏈的相對強弱及外資流向。"),
}
_SURPRISE = re.compile(r"unexpected|surprise|emergency|意外|突發|緊急|暴雷|大幅", re.IGNORECASE)
_UNVERIFIED = re.compile(r"\brumou?rs?\b|\banonymous\b|論壇|傳聞|未證實|匿名|爆料|據稱", re.IGNORECASE)
_EVENT_VARIANTS = {
    "chip-trade-controls": (
        ("semiconductor-tariff", r"tariff|關稅"), ("semiconductor-export-controls", r"export control|出口管制|禁令"),
    ),
    "energy-geopolitical-risk": (
        ("taiwan-strait-risk", r"taiwan strait|台海"), ("middle-east-energy-risk", r"middle east|hormuz|中東"),
    ),
    "ai-demand-repricing": (
        ("tsm-outlook", r"\btsm(?:c)?\b|台積電"), ("nvda-outlook", r"\bnvda\b|\bnvidia\b|輝達"),
        ("cloud-ai-capex", r"\bcsp\b|雲端|capex|資本支出"),
    ),
    "rates-inflation-shock": (
        ("inflation-data-surprise", r"\bcpi\b|通膨數據"), ("fed-policy-surprise", r"\bfed\b|powell|聯準會"),
    ),
}


def compute_objective_d1_score(
    snapshot: MarketSnapshot, thresholds_cfg: dict[str, Any],
) -> tuple[int, list[str]]:
    quotes = snapshot.us_indices | snapshot.macro_indicators | snapshot.us_tech_bellwethers | snapshot.tw_benchmarks
    flags, _, _ = detect_anomaly_flags(snapshot, thresholds_cfg)

    def pct(ticker: str) -> float:
        quote = quotes.get(ticker)
        return (quote.change_pct or 0.0) if quote else 0.0

    def points(value: float, brackets: Iterable[tuple[float, int]]) -> int:
        return next((score for threshold, score in brackets if value >= threshold), 0)

    vix = quotes.get("^VIX")
    tnx = quotes.get("^TNX")
    score = (
        points(abs(pct("^SOX")), ((4, 14), (3, 10), (2, 5)))
        + points(abs(pct("^GSPC")), ((2, 10), (1.5, 7), (1, 3)))
        + points((vix.close or 0) if vix else 0, ((30, 14), (25, 10)))
        + points(pct("^VIX"), ((20, 10), (15, 7)))
        + points(round(abs(tnx.change or 0) * 100, 8) if tnx else 0, ((15, 8), (10, 6)))
        + points(abs(pct("JPY=X")), ((2, 8), (1.5, 6)))
        + points(abs(pct("TSM")), ((4, 8), (3.5, 6)))
    )
    limits = thresholds_cfg.get("sentinel", {})
    for ticker, config_key, threshold, weight in (
        ("CL=F", "cl_move_pct", 5.0, 8),
        ("NQ=F", "nq_futures_move_pct", 2.0, 7),
        ("^TWII", "twii_move_pct", 2.0, 6),
    ):
        if ticker in quotes and abs(pct(ticker)) >= float(limits.get(config_key, threshold)):
            score += weight
            flags.append(f"{ticker}_MOVE")
    return min(score, 30), flags


def _keyword_hits(item: NewsItem, keywords: set[str]) -> set[str]:
    content = f"{item.title} {item.summary}".casefold()
    return {
        word for word in keywords
        if (re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", content)
            if word.isascii() else word in content)
    }


def evaluate_sentinel_prefilter(
    snapshot: MarketSnapshot, news_bundle: list[NewsItem], thresholds_cfg: dict[str, Any],
) -> PrefilterResult:
    objective, flags = compute_objective_d1_score(snapshot, thresholds_cfg)
    keywords = {word.strip().casefold() for word in thresholds_cfg.get("turbulence_keywords", {}).get(
        "high_impact", [],
    ) if word.strip()}
    matches = [(item, hits) for item in news_bundle if (hits := _keyword_hits(item, keywords))]
    reasons = []
    if flags or objective >= 10:
        reasons.append("跨市场价格异常")
    if any(item.tier == 1 for item, _ in matches):
        reasons.append("Tier 1 新闻命中高影响关键词")
    if len({item.source_name.strip().casefold() for item, _ in matches}) >= 2:
        reasons.append("多家来源命中高影响关键词")
    if any(len(hits) >= 2 for _, hits in matches):
        reasons.append("单条新闻命中多个高影响关键词")
    return PrefilterResult(
        triggered=bool(reasons), reasons=reasons, market_anomaly_flags=flags,
        matched_news_ids=[item.source_id for item, _ in matches], objective_d1_score=objective,
    )


def _evidence_status(news: list[NewsItem]) -> VerificationStatus:
    attributable = [item for item in news if item.tier <= 2 and not _UNVERIFIED.search(item.title)]
    authorities = [item for item in attributable if item.tier == 1]
    # Tier 1 同时涵盖官方来源与媒体。以来源标识识别官方发布渠道。
    if any(re.search(
        r"federal reserve|bank of japan|white house|bureau of labor statistics|"
        r"official|press releases|\bsec\b|company filing|investor relations|官方|央行|重訊",
        item.source_name, re.IGNORECASE,
    ) for item in authorities):
        return "官方公告"
    publishers = {
        re.sub(r"\s+(top news|top stories|markets|technology|產經|證券股市|國際財經)$", "", item.source_name.casefold().strip())
        for item in authorities
    }
    if len(publishers) >= 2:
        return "多方權威確認"
    if attributable:
        return "單一媒體報導"
    return _RUMOR


def _clean(text: str, source_ids: set[str]) -> str:
    if _has_compliance_promise(text):
        return _NEUTRAL
    return _SOURCE_ID.sub(lambda match: match[0] if match[0] in source_ids else "來源待核實", text)


def finalize_sentinel_alert(
    draft: SentinelAssessmentDraft, run_meta: RunMetadata, snapshot: MarketSnapshot,
    news_bundle: list[NewsItem], thresholds_cfg: dict[str, Any],
    *, model_tier_used: ModelTier = "rule",
) -> SentinelAlertSchema:
    by_id = {item.source_id: item for item in news_bundle if _SOURCE_ID.fullmatch(item.source_id)}
    cited = [key for key in dict.fromkeys(draft.cited_source_ids) if key in by_id]
    evidence = _evidence_status([by_id[key] for key in cited])
    status = draft.verification_status
    if status in ("官方公告", "多方權威確認") and status != evidence:
        status = evidence
    ceilings = {"官方公告": 15, "多方權威確認": 12, "單一媒體報導": 9, _RUMOR: 5}
    d4_ceiling = min(ceilings[status], ceilings[evidence])
    if status == "單一媒體報導" and evidence == "官方公告":
        d4_ceiling = 15
    objective, _ = compute_objective_d1_score(snapshot, thresholds_cfg)
    breakdown = draft.tsi_breakdown.model_copy(update={
        "d1_market_pricing": min(draft.tsi_breakdown.d1_market_pricing, objective + 4 if objective else 5),
        "d4_source_credibility": min(draft.tsi_breakdown.d4_source_credibility, d4_ceiling),
    })
    capped = breakdown.d1_market_pricing <= 5 and breakdown.d4_source_credibility <= 5
    score = sum(breakdown.model_dump().values())
    if capped:
        score = min(score, 49)
    _, level, label = next(row for row in _LEVELS if score >= row[0])
    source_ids = set(cited)
    values = draft.model_dump()
    for field in (
        "headline", "market_pricing_confirmation", "verified_fact_summary",
        "step1_global", "step2_us_tech_fx", "step3_tw_impact",
    ):
        values[field] = _clean(values[field], source_ids)
    for field in ("watch_metrics_24h", "hedge_and_response_notes"):
        values[field] = [_clean(value, source_ids) for value in values[field]]

    headline = values["headline"]
    if capped and not headline.startswith(_RUMOR_TAG):
        values["headline"] = f"{_RUMOR_TAG} {headline}"
    if objective == 0:
        values["market_pricing_confirmation"] = "本次快照未見顯著跨市場價格反應或行情資料不足。"
    fallback = next(key for key, row in _TRANSMISSION.items() if row[0] == draft.category)
    slug = normalize_event_slug(draft.event_slug, fallback)
    values.update(event_slug=slug, verification_status=status, tsi_breakdown=breakdown, cited_source_ids=cited)
    return SentinelAlertSchema(
        **values, detected_at_tst=run_meta.generated_at_tst, trade_date_tst=run_meta.trade_date_tst,
        event_fingerprint=build_event_fingerprint(run_meta.trade_date_tst, slug),
        tsi_score=score, alert_level=level, regime_label=label, trigger_push_alert=score >= 60,
        is_rumor_capped=capped, model_tier_used=model_tier_used,
    )


def build_rule_based_sentinel_draft(
    snapshot: MarketSnapshot, news_bundle: list[NewsItem], thresholds_cfg: dict[str, Any],
    prefilter: PrefilterResult,
) -> SentinelAssessmentDraft:
    objective, flags = compute_objective_d1_score(snapshot, thresholds_cfg)
    matched_ids = set(prefilter.matched_news_ids)
    candidates = sorted(news_bundle, key=lambda item: (item.source_id not in matched_ids, item.tier))
    event_slug = "cross-market-volatility"
    related: list[NewsItem] = []
    for item in candidates:
        content = f"{item.title} {item.summary}"
        match = next((key for key, row in _TRANSMISSION.items() if row[1] and re.search(
            row[1], content, re.IGNORECASE,
        )), None)
        if match:
            if not related:
                event_slug = match
            if match == event_slug:
                related.append(item)
    if not related:
        related = [item for item in candidates if item.source_id in matched_ids][:1]

    category, _, step1, step2, step3 = _TRANSMISSION[event_slug]
    headline = related[0].title if related else "跨市場價格異常"
    event_slug = next((
        variant for variant, pattern in _EVENT_VARIANTS.get(event_slug, ())
        if re.search(pattern, headline, re.IGNORECASE)
    ), event_slug)
    verification = _evidence_status(related)
    confirmed = verification in ("官方公告", "多方權威確認")
    impact = min(25, 5 + objective // 2 + (7 if confirmed else 2 if related else 0))
    directness = min(20, objective // 3 + (10 if category in ("關稅管制", "AI敘事反轉", "地緣政治") else 6))
    surprise = 9 if _SURPRISE.search(headline) else min(7, objective // 4)
    return SentinelAssessmentDraft(
        headline=headline, event_slug=event_slug, category=category, verification_status=verification,
        tsi_breakdown=TSIBreakdown(
            d1_market_pricing=objective,
            d2_systemic_impact=impact, d3_tw_ai_directness=directness,
            d4_source_credibility={"官方公告": 15, "多方權威確認": 12, "單一媒體報導": 8, _RUMOR: 4 if related else 0}[
                verification
            ],
            d5_surprise_factor=surprise,
        ),
        market_pricing_confirmation=f"客觀價格衝擊 {objective}/30。異常訊號：{'、'.join(flags) or '無'}。",
        verified_fact_summary=(
            f"{related[0].source_name}｜{headline}" if related else "目前尚無可歸因的新聞，持續觀察跨市場價格。"
        ),
        step1_global=step1, step2_us_tech_fx=step2, step3_tw_impact=step3,
        watch_metrics_24h=["VIX、10 年期美債殖利率及美元兌日圓", "那斯達克期貨、TSM ADR 與加權指數"],
        hedge_and_response_notes=["比較美元、美債與原油是否呈現一致避險訊號，並留意價差及流動性。"],
        cited_source_ids=[item.source_id for item in related],
    )
