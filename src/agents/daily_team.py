"""Phase 2 research agents, deterministic fallbacks, and budget expansion."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from google.adk.agents import LlmAgent, ParallelAgent, SequentialAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import ValidationError

from src.agents.fact_check_loop import run_deterministic_audit, run_fact_check_loop
from src.agents.premarket_team import APP_NAME, A1_INSTRUCTION, _is_retryable_model_error, _parse_state_model
from src.calculators.budget_calculator import (
    ComplianceViolationError,
    build_allowed_tw_universe,
    expand_budget_strategies,
)
from src.calculators.paper_tracker import load_paper_eval_summary
from src.config_loader import AppSettings, PipelineDeadlineExceeded
from src.pipeline_deadline import run_sync
from src.publishers.markdown_renderer import (
    _streak,
    format_futures_oi_change,
    format_short_lots,
    short_shares_to_lots,
)
from src.schemas.market import MarketSnapshot, NewsItem, QuoteSnapshot, RunMetadata
from src.schemas.reports import (
    AuditSummary,
    DailyReportSchema,
    ScenarioItem,
    SubsectorStrength,
    SupplyChainOutput,
    TSMADRImplication,
    TWChipsOutput,
    USLinkageOutput,
)
from src.schemas.strategy import (
    A8BudgetStrategyDraft,
    BudgetStrategyBlueprint,
    BudgetStrategyOutput,
    DailyMode,
    FeasibilityScore,
    SingleStrategyBlueprint,
    StrategyAllocationBlueprint,
)

logger = logging.getLogger(__name__)

_RESEARCH_RULES = (
    "使用繁體中文與純研究語氣。只引用快照和新聞已確認的資訊，區分事實、推論和假設。"
    "資料缺漏時明示，禁止產出買賣指令或獲利保證。上市及上櫃指標日期不同時，不直接比較漲跌。"
)
_CHIPS_DIRECTION_RULES = (
    "融券餘額和增減一律以張為單位，使用 short_balance_lots 與 short_change_lots。"
    "連買與連賣天數使用快照的文字標籤，只寫非負天數，例如「連賣 2 日」。"
    "外資台指期未平倉的變動方向嚴格依照 foreign_tx_oi_change_label，淨空時正向變動表示淨空單減少。"
)

_LEVEL_LABELS = {
    "L0": "平靜", "L1": "低度波動", "L2": "中度警戒", "L3": "高度動盪", "L4": "極端系統性衝擊",
}
_BUDGET_STRATEGY_PLANNER = "BudgetStrategyPlanner"
_CHECKPOINT_SCHEMAS: tuple[tuple[str, type], ...] = (
    ("us_linkage", USLinkageOutput),
    ("tw_chips", TWChipsOutput),
    ("supply_chain", SupplyChainOutput),
    ("draft_report", DailyReportSchema),
)
_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (2.0, 4.0, 6.0)
_ADK_ATTEMPT_TIMEOUT_SECONDS: float = 120.0
_MAX_PROMPT_NEWS_ITEMS = 12
_MAX_PROMPT_NEWS_SUMMARY_CHARS = 120
_MAX_PROMPT_MOPS_ITEMS = 12


def _compact_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _compact_quote(quote: QuoteSnapshot | None) -> dict[str, Any] | None:
    if quote is None:
        return None
    row: dict[str, Any] = {"name": quote.name}
    if quote.close is not None:
        row["close"] = quote.close
    if quote.change is not None:
        row["change"] = quote.change
    if quote.change_pct is not None:
        row["change_pct"] = quote.change_pct
    if quote.as_of_date:
        row["as_of_date"] = quote.as_of_date
    if quote.tw_linked_group:
        row["tw_linked_group"] = quote.tw_linked_group
    if quote.flag:
        row["flag"] = quote.flag
    return row


def _compact_quote_map(quotes: dict[str, QuoteSnapshot]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for key, quote in quotes.items():
        compact = _compact_quote(quote)
        if compact is not None:
            result[key] = compact
    return result


def _compact_model_dict(model: Any) -> dict[str, Any]:
    return {
        key: value
        for key, value in model.model_dump().items()
        if value is not None and value != "" and value != [] and value != {}
    }


def _build_compact_snapshot_json(snapshot: MarketSnapshot) -> str:
    tw = snapshot.tw_market
    inst = _compact_model_dict(tw.institutional)
    inst["foreign_streak"] = _streak(inst.pop("foreign_streak_days"), tw.institutional.foreign_net_bn)
    inst["trust_streak"] = _streak(inst.pop("trust_streak_days"), tw.institutional.trust_net_bn)
    margin = _compact_model_dict(tw.margin)
    for field in ("balance", "change"):
        shares = margin.pop(f"short_{field}_shares", None)
        if shares is not None:
            margin[f"short_{field}_lots"] = short_shares_to_lots(shares)
    margin["short_unit"] = "張"
    futures = _compact_model_dict(tw.futures)
    futures["foreign_tx_oi_change_label"] = format_futures_oi_change(
        tw.futures.foreign_tx_net_oi, tw.futures.foreign_tx_oi_change,
    )
    tw_payload: dict[str, Any] = {
        "as_of_date": tw.as_of_date,
        "taiex_turnover_bn": tw.taiex_turnover_bn,
        "taiex_index": _compact_quote(tw.taiex_index),
        "otc_index": _compact_quote(tw.otc_index),
        "institutional": inst,
        "margin": margin,
        "futures": futures,
        "ai_supply_chain": _compact_quote_map(tw.ai_supply_chain),
        "core_etfs": _compact_quote_map(tw.core_etfs),
        "mops_highlights": [
            {
                "code": item.code,
                "company": item.company,
                "subject": item.subject,
                "date_tst": item.date_tst,
            }
            for item in tw.mops_highlights[:_MAX_PROMPT_MOPS_ITEMS]
        ],
    }
    if tw.otc_institutional_net_shares:
        tw_payload["otc_institutional_net_shares"] = tw.otc_institutional_net_shares
    if tw.data_gaps:
        tw_payload["data_gaps"] = tw.data_gaps

    payload: dict[str, Any] = {
        "captured_at_tst": snapshot.captured_at_tst,
        "baseline_tsi_score": snapshot.baseline_tsi_score,
        "baseline_alert_level": snapshot.baseline_alert_level,
        "data_status": snapshot.data_status,
        "us_indices": _compact_quote_map(snapshot.us_indices),
        "macro_indicators": _compact_quote_map(snapshot.macro_indicators),
        "us_tech_bellwethers": _compact_quote_map(snapshot.us_tech_bellwethers),
        "tw_benchmarks": _compact_quote_map(snapshot.tw_benchmarks),
        "tsm_adr": _compact_model_dict(snapshot.tsm_adr),
        "tw_market": {k: v for k, v in tw_payload.items() if v is not None},
    }
    if snapshot.anomaly_flags:
        payload["anomaly_flags"] = snapshot.anomaly_flags
    if snapshot.data_gaps:
        payload["data_gaps"] = snapshot.data_gaps
    return _compact_json(payload)


def _build_compact_news_json(news_bundle: list[NewsItem]) -> str:
    compact_items: list[dict[str, Any]] = []
    for item in news_bundle[:_MAX_PROMPT_NEWS_ITEMS]:
        row: dict[str, Any] = {
            "source_id": item.source_id,
            "title": item.title,
            "source_name": item.source_name,
            "published_at_tst": item.published_at_tst,
        }
        if item.matched_keywords:
            row["matched_keywords"] = item.matched_keywords
        summary = " ".join(item.summary.split())
        if summary:
            if len(summary) > _MAX_PROMPT_NEWS_SUMMARY_CHARS:
                summary = summary[: _MAX_PROMPT_NEWS_SUMMARY_CHARS - 1] + "…"
            row["summary"] = summary
        compact_items.append(row)
    return _compact_json(compact_items)


def _build_initial_daily_state(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    custom_budget_twd: int | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    priced = {
        code: row for code, row in build_allowed_tw_universe(settings, snapshot).items()
        if row["price"] is not None
    }
    summary = load_paper_eval_summary()
    paper_context = {}
    if summary.sample_count and summary.as_of_date and summary.as_of_date <= date.fromisoformat(run_meta.trade_date_tst):
        paper_context = summary.model_dump(mode="json", exclude={"data_gaps"})
    state = {
        "run_meta_json": _compact_json(run_meta.model_dump()),
        "market_snapshot_json": _build_compact_snapshot_json(snapshot),
        "news_bundle_json": _build_compact_news_json(news_bundle),
        "allowed_universe_json": _compact_json(priced),
        "paper_eval_summary_json": _compact_json(paper_context),
        "budget_rules_json": _compact_json(
            {**settings.budget_tiers, "custom_budget_twd": custom_budget_twd}
        ),
    }
    return state, priced


def _harvest_valid_checkpoints(
    session_state: dict[str, Any],
    target: dict[str, Any],
) -> list[str]:
    captured: list[str] = []
    for key, schema_cls in _CHECKPOINT_SCHEMAS:
        if key in target or key not in session_state:
            continue
        raw = session_state.get(key)
        try:
            _parse_state_model(raw, schema_cls)
        except Exception:
            continue
        target[key] = raw
        captured.append(key)
    return captured


@dataclass(frozen=True)
class DailyPipelineOutputs:
    us_linkage: USLinkageOutput
    tw_chips: TWChipsOutput
    supply_chain: SupplyChainOutput
    report: DailyReportSchema
    strategy_output: BudgetStrategyOutput | None
    audit_summary: AuditSummary | None = None


def build_daily_adk_agent(
    settings: AppSettings,
    mode: DailyMode = "premarket",
    flash_model_override: str | None = None,
    pro_model_override: str | None = None,
    use_parallel: bool = True,
    skip_keys: set[str] | frozenset[str] | None = None,
) -> SequentialAgent:
    flash = flash_model_override or settings.flash_model
    pro = pro_model_override or settings.pro_model
    focus = (
        "盤後覆盤，以台股當日收盤、成交值、上市上櫃相對強弱與籌碼為主，並提供隔日三情境。"
        if mode == "postmarket"
        else "盤前早報，以美股連動、台股前一交易日籌碼與今日開盤三情境為主。"
    )

    def analyst(name: str, key: str, schema: type, model: str, prompt: str) -> LlmAgent:
        return LlmAgent(
            name=name, model=model, instruction=prompt + "\n" + _RESEARCH_RULES,
            output_schema=schema, output_key=key, include_contents="none",
            generate_content_config=types.GenerateContentConfig(temperature=0.2),
        )

    a1 = analyst("USLinkageAnalyst", "us_linkage", USLinkageOutput, flash, A1_INSTRUCTION)
    a2 = analyst(
        "TWChipsAnalyst", "tw_chips", TWChipsOutput, flash,
        "你是 A2 台股籌碼研究員。以 {market_snapshot_json} 分析上市三大法人、連買賣、"
        "外資台股期貨淨未平倉、信用交易與上市櫃強弱。使用個別欄位日期，禁止補寫缺漏數值。"
        + _CHIPS_DIRECTION_RULES,
    )
    a3 = analyst(
        "AISupplyChainAnalyst", "supply_chain", SupplyChainOutput, flash,
        "你是 A3 台灣 AI 供應鏈研究員。以 {market_snapshot_json} 與 {news_bundle_json} 分析當期"
        "各次族群相對強弱與 MOPS 觀察線索。個股與公告僅能取自快照，股價波動與新聞關係以可驗證的證據為準。",
    )
    a5 = analyst(
        "ChiefStrategist", "draft_report", DailyReportSchema, pro,
        "你是 A5 首席策略合成官。" + focus +
        "\n執行資訊 {run_meta_json}\n市場快照 {market_snapshot_json}\n新聞 {news_bundle_json}"
        "\n美股連動 {us_linkage}\n台股籌碼 {tw_chips}\nAI 供應鏈 {supply_chain}"
        "\n以基準、樂觀、風險的順序各寫一個情境。穩定使用快照的 TSI 與燈號。"
        "盤後將 one_line_tw_opening_bias 填成台股收盤定調，並填 next_day_watchpoints。"
        "缺少當日籌碼時揭露缺漏。" + _CHIPS_DIRECTION_RULES,
    )
    a8 = analyst(
        _BUDGET_STRATEGY_PLANNER, "strategy_blueprint", A8BudgetStrategyDraft, pro,
        "你是 A8 預算策略研究員。依 {run_meta_json}、報告 {draft_report}、籌碼 {tw_chips} 與產業 "
        "{supply_chain} 提出 conservative、balanced、aggressive 各一套試算藍圖。"
        "\n只使用 {allowed_universe_json} 內已提供收盤價的標的，照錄其代號、ticker、名稱與類型。"
        "\n參考近四週紙上績效 {paper_eval_summary_json} 的校準建議；僅有少量樣本時維持原評分準則。"
        "\n遵守 {budget_rules_json}，任何藍圖文字均不得出現其中的禁止用語或商品，即使是引用或否定句；"
        "若需提及盤面信用交易變化，請改用「信用籌碼」或「散戶籌碼」等中性用語替代。"
        "\n每套配置權重合計最多 100%，可留現金。"
        "填寫 F1 至 F4 整數分項（嚴格遵守上限：f1_trend_chips 0–30、f2_valuation_liquidity 0–25、"
        "f3_budget_efficiency 0–25、f4_risk_reward 0–20），總分由程式計算。"
        "停損與獲利情境使用正百分比，說明各策略的失效條件。股數和費用由程式計算。",
    )
    skipped = skip_keys or frozenset()
    research = [agent for agent in (a1, a2, a3) if agent.output_key not in skipped]
    stages: list[Any] = []
    if len(research) > 1 and use_parallel:
        stages.append(ParallelAgent(name="ResearchParallelStage", sub_agents=research))
    else:
        stages.extend(research)
    if "draft_report" not in skipped:
        stages.append(a5)
    if "strategy_blueprint" not in skipped or not stages:
        stages.append(a8)
    return SequentialAgent(name="DailyReportPipeline", sub_agents=stages)


def _pct(value: float | None) -> str:
    return f"{value:+.2f}%" if value is not None else "資料暫缺"


def _move(quote: QuoteSnapshot | None) -> float | None:
    return quote.change_pct if quote else None


def _signed(value: float | int | None, unit: str, decimals: int = 2) -> str:
    return f"{value:+,.{decimals}f} {unit}" if value is not None else "資料暫缺"


def _us_research(snapshot: MarketSnapshot) -> USLinkageOutput:
    sox = _move(snapshot.us_indices.get("^SOX"))
    nvda = _move(snapshot.us_tech_bellwethers.get("NVDA"))
    tsm = _move(snapshot.us_tech_bellwethers.get("TSM"))
    rates = snapshot.macro_indicators.get("^TNX")
    fx = snapshot.macro_indicators.get("TWD=X")
    if sox and nvda and sox * nvda < 0:
        regime, tone = "divergence", "費半與輝達走勢分歧"
    elif sox is not None and sox >= 0.8:
        regime, tone = "risk_on", "費半走強"
    elif sox is not None and sox <= -0.8:
        regime, tone = "risk_off", "費半承壓"
    elif sox is None:
        regime, tone = "neutral", "費半資料暫缺"
    else:
        regime, tone = "neutral", "費半區間整理"
    premium = snapshot.tsm_adr.premium_pct
    bias = "偏多" if tsm is not None and tsm >= 0.5 else "偏空" if tsm is not None and tsm <= -0.5 else "中性"
    return USLinkageOutput(
        us_market_regime=regime,
        sox_and_ai_summary=f"{tone}。費半 {_pct(sox)}，輝達 {_pct(nvda)}。",
        tsm_adr_implication=TSMADRImplication(
            adr_change_pct=tsm, premium_pct=premium, tw_2330_opening_bias=bias,
            reasoning=f"台積電 ADR {_pct(tsm)}，溢折價 {_pct(premium)}。",
        ),
        macro_rates_fx_pressure=(
            f"美國十年期殖利率變動 {_signed(rates.change * 100 if rates and rates.change is not None else None, '基點', 1)}，"
            f"美元兌新台幣 {_pct(_move(fx))}。"
        ),
        data_gaps=list(snapshot.data_gaps),
    )


def _chips_research(snapshot: MarketSnapshot) -> TWChipsOutput:
    tw = snapshot.tw_market
    inst, margin, futures = tw.institutional, tw.margin, tw.futures
    foreign, trust = inst.foreign_net_bn, inst.trust_net_bn
    if foreign and trust and foreign * trust < 0:
        regime = "土洋對作"
    elif inst.total_net_bn is not None and inst.total_net_bn < 0:
        regime = "法人偏空"
    elif foreign is not None and foreign > 0:
        regime = "外資偏多"
    else:
        regime = "法人中性"
    oi = futures.foreign_tx_net_oi
    oi_change = futures.foreign_tx_oi_change
    oi_tone = "淨空" if oi is not None and oi < 0 else "淨多" if oi is not None and oi > 0 else "部位觀察"
    twii = snapshot.tw_benchmarks.get("^TWII") or tw.taiex_index
    otc_pct, twii_pct = _move(tw.otc_index), _move(twii)
    breadth = "櫃買與加權指數缺少同交易日漲跌資料。"
    if tw.otc_index and twii and tw.otc_index.as_of_date == twii.as_of_date and otc_pct is not None and twii_pct is not None:
        difference = otc_pct - twii_pct
        breadth = f"櫃買 {_pct(otc_pct)}，加權 {_pct(twii_pct)}，櫃買相對差 {_signed(difference, '個百分點')}。"

    return TWChipsOutput(
        chips_regime=regime,
        institutional_summary=(
            f"上市外資 {_signed(foreign, '億元')}，投信 {_signed(trust, '億元')}，"
            f"自營商 {_signed(inst.dealer_net_bn, '億元')}，合計 {_signed(inst.total_net_bn, '億元')}。"
        ),
        futures_oi_assessment=(
            f"外資台指期{oi_tone} {_signed(oi, '口', 0)}，前次差 {format_futures_oi_change(oi, oi_change)}。"
        ),
        margin_retail_sentiment=(
            f"融資增減 {_signed(margin.margin_change_bn, '億元')}，"
            f"融券增減 {format_short_lots(margin.short_change_shares, signed=True, suffix=' 張')}。"
        ),
        otc_vs_taiex_breadth=breadth,
        key_chip_signals=list(snapshot.anomaly_flags),
        data_gaps=list(tw.data_gaps),
    )


def _supply_research(settings: AppSettings, snapshot: MarketSnapshot) -> SupplyChainOutput:
    tw = snapshot.tw_market
    groups: dict[str, list[tuple[str, QuoteSnapshot | None]]] = {}
    for item in settings.watchlist.get("tw_ai_supply_chain", []):
        quote = tw.ai_supply_chain.get(item["ticker"])
        date_aligned = quote and (not tw.as_of_date or quote.as_of_date == tw.as_of_date)
        groups.setdefault(item["subsector"], []).append((item["name"], quote if date_aligned else None))
    breakdown = []
    advances = declines = comparable = 0
    for subsector, entries in groups.items():
        positive = sorted(
            (quote for _, quote in entries if quote and quote.change_pct is not None and quote.change_pct > 0),
            key=lambda quote: -(quote.change_pct or 0),
        )
        negative = sorted(
            (quote for _, quote in entries if quote and quote.change_pct is not None and quote.change_pct < 0),
            key=lambda quote: quote.change_pct or 0,
        )
        quoted = sum(_move(quote) is not None for _, quote in entries)
        advances += len(positive)
        declines += len(negative)
        comparable += quoted
        bias = "強勢" if len(positive) > quoted / 2 else "偏弱" if len(negative) > quoted / 2 else "分歧"
        breakdown.append(SubsectorStrength(
            subsector=subsector,
            leaders=[f"{q.name} {_pct(q.change_pct)}" for q in positive[:3]],
            laggards=[f"{q.name} {_pct(q.change_pct)}" for q in negative[:3]],
            momentum_bias=bias,
            driver_note=(
                f"同交易日可比 {quoted}/{len(entries)} 檔，上漲 {len(positive)} 檔、下跌 {len(negative)} 檔。"
                if quoted else "同交易日漲跌資料暫缺。"
            ),
        ))
    if comparable >= 2 and advances / comparable >= 0.8:
        regime = "全面走強"
    elif comparable >= 2 and declines / comparable >= 0.8:
        regime = "集體承壓"
    elif advances and declines and abs(advances - declines) <= 2 and (_move(snapshot.tw_benchmarks.get("^TWII")) or 0) > 0:
        regime = "高檔分歧"
    else:
        regime = "族群輪動"
    ranked = sorted(
        (q for q in tw.ai_supply_chain.values() if q.change_pct is not None and q.as_of_date == tw.as_of_date),
        key=lambda quote: -(quote.change_pct or 0),
    )
    return SupplyChainOutput(
        ai_chain_regime=regime,
        core_theme_summary=(
            f"{comparable} 檔同交易日可比，{advances} 檔上漲、{declines} 檔下跌。"
            if comparable else "AI 供應鏈報價暫缺，族群強弱尚待確認。"
        ),
        subsector_breakdown=breakdown,
        mops_catalysts=[f"{item.date_tst} {item.company}：{item.subject}" for item in tw.mops_highlights],
        watch_stocks=[q.ticker for q in ranked[:3]],
        data_gaps=[gap for gap in tw.data_gaps if "MOPS" in gap or ".TW" in gap],
    )


def _report(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    us: USLinkageOutput,
    chips: TWChipsOutput,
    supply: SupplyChainOutput,
) -> DailyReportSchema:
    postmarket = run_meta.mode == "postmarket"
    taiex = snapshot.tw_benchmarks.get("^TWII") or snapshot.tw_market.taiex_index
    tw_move = _move(taiex)
    us_move = _move(snapshot.us_indices.get("^SOX"))
    direction = tw_move if postmarket else us_move
    session = "隔日" if postmarket else "今日"
    if direction is None:
        trigger, behavior = "主要指標更新且開盤後量價形成可比樣本", "先觀察權值與櫃買指數能否同步形成方向。"
    elif direction >= 0.5:
        trigger = f"{session}開盤延續前期漲勢，成交量溫和"
        behavior = "權值支撐下區間整理，觀察買盤能否擴及中小型族群。"
    elif direction <= -0.5:
        trigger = f"{session}早盤回測前期低點，量能未進一步放大"
        behavior = "盤面承壓整理，觀察權值電子與櫃買能否止穩。"
    else:
        trigger, behavior = f"{session}開盤接近平盤，兩市方向未形成共識", "資金輪動，觀察權值與 AI 族群量能差異。"

    bias = us.tsm_adr_implication.tw_2330_opening_bias
    if postmarket:
        summary = f"加權收盤 {_pct(tw_move)}。{chips.otc_vs_taiex_breadth}"
    elif us_move is None and us.tsm_adr_implication.adr_change_pct is None:
        summary = "隔夜關鍵指標暫缺，台股開盤方向待確認。"
    else:
        summary = f"費半 {_pct(us_move)}，台積電 ADR {_pct(us.tsm_adr_implication.adr_change_pct)}，開盤觀察偏向{bias}。"
    conflict = "觀察權值主導的指數與 AI 次族群的走勢能否同步。"
    if tw_move is not None and us_move is not None and tw_move * us_move < 0:
        conflict = "加權與費半最近收盤方向相反，觀察台股本地籌碼能否延續自身走勢。"
    elif chips.chips_regime == "土洋對作":
        conflict = "外資與投信現貨方向分歧，觀察買盤是否擴散至櫃買族群。"

    level = snapshot.baseline_alert_level
    source_notes = [
        f"後續事件線索來自 {news.source_name}（{news.source_id}）。"
        for news in news_bundle if news.matched_keywords
    ][:2]
    return DailyReportSchema(
        trade_date_tst=run_meta.trade_date_tst, mode="postmarket" if postmarket else "premarket",
        alert_level=level, tsi_score=snapshot.baseline_tsi_score, regime_label=_LEVEL_LABELS[level],
        one_line_us_summary=us.sox_and_ai_summary,
        one_line_tw_opening_bias=summary,
        key_conflict_or_watchpoint=conflict,
        sox_and_ai_analysis=us.sox_and_ai_summary,
        ai_supply_chain_notes=[f"{row.subsector}：{row.driver_note}" for row in supply.subsector_breakdown],
        active_risk_summary=(
            f"TSI 為 {snapshot.baseline_tsi_score}/100，燈號 {level}。"
            + ("異常旗標：" + "、".join(snapshot.anomaly_flags) if snapshot.anomaly_flags else "目前無已觸發旗標。")
        ),
        macro_calendar_watch=source_notes,
        scenarios=[
            ScenarioItem(
                scenario_type="基準情境 (Base)", trigger_condition=trigger,
                expected_behavior=behavior, watch_indicators_and_sectors="加權、櫃買、台積電與 AI 族群量能",
            ),
            ScenarioItem(
                scenario_type="樂觀情境 (Bull)",
                trigger_condition=f"{session}台積電與櫃買同向走強，AI 成交量隨價格上升",
                expected_behavior="權值買盤擴散至先進封裝與伺服器族群",
                watch_indicators_and_sectors="先進封裝、伺服器與散熱的相對漲跌及成交量",
            ),
            ScenarioItem(
                scenario_type="風險情境 (Bear)",
                trigger_condition=f"{session}權值與櫃買同步跌破早盤低點，台幣再度走弱",
                expected_behavior="風險偏好降溫，個股分歧與波動幅度可能擴大",
                watch_indicators_and_sectors="美元兌新台幣、權值半導體及高波動個股",
            ),
        ],
        tw_chips_summary=chips.institutional_summary,
        supply_chain_summary=supply.core_theme_summary,
        next_day_watchpoints=[conflict, "追蹤加權與櫃買的成交值、外資現貨流向及 AI 族群強弱。"] if postmarket else [],
    )


def _rule_blueprint(
    settings: AppSettings, run_meta: RunMetadata, snapshot: MarketSnapshot, report: DailyReportSchema,
) -> BudgetStrategyBlueprint:
    universe = build_allowed_tw_universe(settings, snapshot)
    tw = snapshot.tw_market
    move = (
        _move(snapshot.tw_benchmarks.get("^TWII") or tw.taiex_index)
        if report.mode == "postmarket" else _move(snapshot.us_indices.get("^SOX"))
    )
    stance = "行情資訊有限，維持較高現金比重"
    if move is not None:
        stance = "風險偏好改善，觀察量價延續" if move >= 0.5 else (
            "盤面承壓，觀察現金緩衝承受度" if move <= -0.5 else "盤勢整理，觀察族群相對強弱"
        )
    cash_heavy = move is None or move <= -0.5 or snapshot.baseline_tsi_score >= 60 or (
        tw.institutional.total_net_bn is not None and tw.institutional.total_net_bn <= -30
    )
    ranked = sorted(
        (q for q in tw.ai_supply_chain.values()
         if q.ticker != "2330.TW" and q.change_pct is not None and q.as_of_date == tw.as_of_date
         and universe.get(q.ticker.split(".")[0], {}).get("price")),
        key=lambda quote: (-(quote.change_pct or 0), quote.ticker),
    )
    leaders = [q.ticker.split(".")[0] for q in ranked[:2]]
    aggressive_codes = [*leaders, "2330"] if leaders else ["2330", "2317", "2382"]
    plans = []
    for strategy_id, label, codes, weights, stop, profit, thesis in (
        ("conservative", "穩健防禦型", ["00878", "00679B", "0050"], [35, 30, 15], 5.0, 10.0, "比較股息、市值與長天期債券 ETF 的波動來源，保留現金管理利率風險。"),
        ("balanced", "均衡配置型", ["0050", "2330", "00891"], [40, 30, 20], 7.0, 14.0, "用市值與產業 ETF 比較台積電集中度與半導體共同波動。"),
        ("aggressive", "積極動能型", aggressive_codes, [33, 32, 30], 9.0, 18.0, "以相對漲跌優先排列可比 AI 標的，估算集中度與較大回撤。"),
    ):
        candidates = [(code, weight) for code, weight in zip(codes, weights) if code in universe]
        priced = [(code, weight) for code, weight in candidates if universe[code]["price"]]
        # With no usable quote, keep the research template and let sizing disclose the missing price.
        candidates = priced or candidates or [(next(iter(universe)), 30)]
        factor = 0.75 if cash_heavy else 1.0
        allocations = [
            StrategyAllocationBlueprint(
                code=code, ticker=universe[code]["ticker"], name=universe[code]["name"],
                asset_type=universe[code]["asset_type"], target_weight_pct=round(weight * factor, 2),
                entry_note="以已公布的收盤價為試算基準，後續觀察價格與波動變化。",
                stop_loss_pct=stop, take_profit_pct=profit,
            )
            for code, weight in candidates
        ]
        institutional = tw.institutional.total_net_bn
        flow_score = 3 if institutional is not None and institutional > 0 else 0
        f1 = (9 if move is None else 16 if move >= 0.5 else 8 if move <= -0.5 else 13) + flow_score
        f2 = min(10, 3 * len(priced))
        f3 = min(25, 7 * len(priced) + 3 * sum(a.asset_type == "etf" for a in allocations)) if priced else 0
        f4 = {"conservative": 16, "balanced": 13, "aggressive": 10}[strategy_id]
        plans.append(SingleStrategyBlueprint(
            strategy_id=strategy_id,
            title=f"{label}研究情境",
            style_label=label,
            market_condition_fit=stance,
            core_thesis=thesis,
            stop_loss_discipline=f"以試算價下跌 {stop:g}% 檢視回撤，跳空時另行估算損失。",
            invalidated_if="原有相對強弱條件反轉，或價格與成交量持續偏離情境假設。",
            feasibility=FeasibilityScore(
                f1_trend_chips=f1, f2_valuation_liquidity=f2, f3_budget_efficiency=f3,
                f4_risk_reward=f4, total_score=f1 + f2 + f3 + f4,
                rationale="F1 依指數方向及法人合計，F2 依可用報價覆蓋率保守給分，F3 依報價與 ETF 配置，F4 依停損幅度。估值與流動性尚待補充驗證。",
            ),
            allocations=allocations,
        ))
    return BudgetStrategyBlueprint(
        trade_date_tst=run_meta.trade_date_tst, mode=report.mode, overall_stance=stance, strategies=plans,
    )


def run_rule_based_daily_team(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    custom_budget_twd: int | None = None,
) -> DailyPipelineOutputs | None:
    if snapshot.data_status == "UNASSESSABLE":
        return None
    us = _us_research(snapshot)
    chips = _chips_research(snapshot)
    supply = _supply_research(settings, snapshot)
    report = _report(run_meta, snapshot, news_bundle, us, chips, supply)
    blueprint = _rule_blueprint(settings, run_meta, snapshot, report)
    strategy = expand_budget_strategies(blueprint, settings, snapshot, custom_budget_twd)
    report, strategy, audit = run_deterministic_audit(settings, run_meta, snapshot, news_bundle, report, strategy)
    return DailyPipelineOutputs(us, chips, supply, report, strategy, audit)


def _finalize_daily_outputs(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    mode: DailyMode,
    state: dict[str, Any],
    priced: dict[str, dict[str, Any]],
    custom_budget_twd: int | None,
    a8_error: Exception | None = None,
) -> DailyPipelineOutputs:
    us = _parse_state_model(state.get("us_linkage"), USLinkageOutput)
    chips = _parse_state_model(state.get("tw_chips"), TWChipsOutput)
    supply = _parse_state_model(state.get("supply_chain"), SupplyChainOutput)
    draft = _parse_state_model(state.get("draft_report"), DailyReportSchema)
    scenario_order = ("基準情境 (Base)", "樂觀情境 (Bull)", "風險情境 (Bear)")
    by_type = {scenario.scenario_type: scenario for scenario in draft.scenarios}
    scenarios = (
        [by_type[kind] for kind in scenario_order]
        if all(kind in by_type for kind in scenario_order)
        else _report(run_meta, snapshot, news_bundle, us, chips, supply).scenarios
    )
    report = draft.model_copy(update={
        "mode": mode,
        "trade_date_tst": run_meta.trade_date_tst,
        "tsi_score": snapshot.baseline_tsi_score,
        "alert_level": snapshot.baseline_alert_level,
        "regime_label": draft.regime_label.strip() or _LEVEL_LABELS[snapshot.baseline_alert_level],
        "scenarios": scenarios,
    })
    if a8_error is None:
        try:
            strategy_draft = _parse_state_model(state.get("strategy_blueprint"), A8BudgetStrategyDraft)
            blueprint_data = strategy_draft.model_dump()
            for plan, plan_data in zip(strategy_draft.strategies, blueprint_data["strategies"]):
                plan_data["feasibility"]["total_score"] = plan.feasibility.component_sum()
            blueprint = BudgetStrategyBlueprint.model_validate(blueprint_data)
            if blueprint.mode != mode or blueprint.trade_date_tst != run_meta.trade_date_tst:
                raise ComplianceViolationError("策略日期或模式不符")
            if any(a.code not in priced for plan in blueprint.strategies for a in plan.allocations):
                raise ComplianceViolationError("策略包含無報價或非白名單標的")
            strategy = expand_budget_strategies(blueprint, settings, snapshot, custom_budget_twd)
        except ValueError as exc:
            a8_error = exc
    if a8_error is not None:
        if isinstance(a8_error, ValidationError):
            error_details = a8_error.errors(include_input=False, include_context=False)[0]
            location = error_details["loc"]
            if error_details["type"] == "extra_forbidden":
                location = location[:-1]
            reason = " → ".join((*map(str, location), error_details["msg"]))
        else:
            event_code = str(a8_error).removeprefix(
                f"ADK {_BUDGET_STRATEGY_PLANNER} event failed (",
            ).removesuffix(")")
            reason = event_code if event_code in {
                "MAX_TOKENS", "503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED",
                "404", "NOT_FOUND", "DEADLINE_EXCEEDED",
            } else "策略規劃未完成"
        logger.warning("A8 output rejected: %s (%s)", type(a8_error).__name__, reason[:200])
        strategy = expand_budget_strategies(
            _rule_blueprint(settings, run_meta, snapshot, report), settings, snapshot, custom_budget_twd,
        )
        strategy.compliance_notes.append("A8 藍圖執行失敗或未通過檢查，已改用確定性規則試算。")
    return DailyPipelineOutputs(us, chips, supply, report, strategy)


async def _run_daily_adk_once(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    flash_model: str,
    pro_model: str,
    use_parallel: bool,
    attempt_idx: int,
    custom_budget_twd: int | None,
    *,
    seed_state: dict[str, Any] | None = None,
    retry_a8_on_retryable_error: bool = False,
) -> DailyPipelineOutputs:
    mode: DailyMode = "postmarket" if run_meta.mode == "postmarket" else "premarket"
    skip_keys = (
        frozenset(key for key, _ in _CHECKPOINT_SCHEMAS if key in seed_state)
        if seed_state
        else frozenset()
    )
    def build_attempt():
        pipeline_options = {"skip_keys": skip_keys} if skip_keys else {}
        pipeline = build_daily_adk_agent(settings, mode, flash_model, pro_model, use_parallel, **pipeline_options)
        state, priced = _build_initial_daily_state(settings, run_meta, snapshot, news_bundle, custom_budget_twd)
        return pipeline, state, priced

    pipeline, state, priced = await run_sync(build_attempt)
    if seed_state:
        state.update({key: seed_state[key] for key in skip_keys})

    sessions = InMemorySessionService()
    session = await sessions.create_session(
        app_name=APP_NAME, user_id="scheduler", session_id=f"{run_meta.run_id}-daily{attempt_idx}",
        state=state,
    )
    runner = Runner(app_name=APP_NAME, agent=pipeline, session_service=sessions)
    prompt = types.Content(role="user", parts=[types.Part(text="請依執行資訊產出台股研究日報。")])
    a8_error: Exception | None = None
    try:
        async with aclosing(runner.run_async(user_id="scheduler", session_id=session.id, new_message=prompt)) as events:
            async for event in events:
                if event.error_code:
                    error = RuntimeError(f"ADK {event.author} event failed ({event.error_code})")
                    if event.author != _BUDGET_STRATEGY_PLANNER:
                        raise error
                    if retry_a8_on_retryable_error and _is_retryable_model_error(error):
                        raise error
                    a8_error = error
                    break
    except (ValidationError, json.JSONDecodeError) as exc:
        a8_error = exc
    except asyncio.CancelledError:
        # The in-memory service is local. Avoid an extra awaited session lookup
        # after cancellation, since it would run outside the attempt's budget.
        if seed_state is not None:
            _harvest_valid_checkpoints(session.state, seed_state)
        raise
    finally:
        if seed_state is not None and not asyncio.current_task().cancelling():
            latest = await sessions.get_session(
                app_name=APP_NAME, user_id="scheduler", session_id=session.id,
            )
            if latest is not None:
                captured = _harvest_valid_checkpoints(latest.state, seed_state)
                if captured:
                    logger.info("Checkpointed completed ADK stages: %s", captured)

    final = await sessions.get_session(app_name=APP_NAME, user_id="scheduler", session_id=session.id)
    if final is None:
        raise RuntimeError("Daily ADK session missing")
    final_state = final.state
    required = tuple(key for key, _ in _CHECKPOINT_SCHEMAS)
    if a8_error is not None and not all(key in final_state for key in required):
        raise a8_error
    return await run_sync(lambda: _finalize_daily_outputs(
        settings=settings,
        run_meta=run_meta,
        snapshot=snapshot,
        news_bundle=news_bundle,
        mode=mode,
        state=final_state,
        priced=priced,
        custom_budget_twd=custom_budget_twd,
        a8_error=a8_error,
    ))


async def run_adk_daily_team(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    custom_budget_twd: int | None = None,
    *,
    deadline: float | None = None,
) -> DailyPipelineOutputs | None:
    if snapshot.data_status == "UNASSESSABLE":
        return None
    if not settings.gemini_api_key:
        raise RuntimeError("Gemini 或 Vertex API 金鑰未設定")
    attempts = [
        (settings.flash_model, settings.pro_model, True),
        ("gemini-3.5-flash", "gemini-3.5-flash", False),
        ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", False),
        ("gemini-3.6-flash", "gemini-3.1-flash-lite", False),
    ]
    mode: DailyMode = "postmarket" if run_meta.mode == "postmarket" else "premarket"
    if deadline is None:
        deadline = time.monotonic() + (
            settings.pipeline_total_deadline_seconds - settings.pipeline_fallback_reserve_seconds
        )

    async def audit(outputs: DailyPipelineOutputs) -> DailyPipelineOutputs:
        fallback_chips = _chips_research(snapshot)
        fallback_report = _report(
            run_meta, snapshot, news_bundle, _us_research(snapshot), fallback_chips,
            _supply_research(settings, snapshot),
        )

        def fallback_strategy(report: DailyReportSchema) -> BudgetStrategyOutput:
            return expand_budget_strategies(
                _rule_blueprint(settings, run_meta, snapshot, report), settings, snapshot, custom_budget_twd,
            )

        audited_chips = outputs.tw_chips

        def set_chips(clean: TWChipsOutput) -> None:
            nonlocal audited_chips
            audited_chips = clean

        report, strategy, summary = await run_fact_check_loop(
            settings, run_meta, snapshot, news_bundle, outputs.report, outputs.strategy_output,
            fallback_report=fallback_report, fallback_strategy_fn=fallback_strategy,
            tw_chips=outputs.tw_chips, fallback_tw_chips=fallback_chips, on_tw_chips_remediated=set_chips,
            deadline=deadline, enable_llm=not run_meta.is_mock,
        )
        if (report, strategy, summary, audited_chips) == (
            outputs.report, outputs.strategy_output, outputs.audit_summary, outputs.tw_chips,
        ):
            return outputs
        return replace(outputs, tw_chips=audited_chips, report=report, strategy_output=strategy, audit_summary=summary)

    checkpoint_state: dict[str, Any] = {}
    for idx, (flash, pro, parallel) in enumerate(attempts, start=1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PipelineDeadlineExceeded
        has_more = idx < len(attempts)
        if checkpoint_state:
            logger.info(
                "Attempt %d resuming with %d checkpointed stage(s): %s",
                idx,
                len(checkpoint_state),
                sorted(checkpoint_state.keys()),
            )
        try:
            attempt_budget = min(_ADK_ATTEMPT_TIMEOUT_SECONDS, remaining)
            attempt_end = time.monotonic() + attempt_budget
            async with asyncio.timeout(attempt_budget):
                result = await _run_daily_adk_once(
                    settings=settings, run_meta=run_meta, snapshot=snapshot, news_bundle=news_bundle,
                    flash_model=flash, pro_model=pro, use_parallel=parallel, attempt_idx=idx,
                    custom_budget_twd=custom_budget_twd,
                    seed_state=checkpoint_state,
                    retry_a8_on_retryable_error=has_more,
                )
            if time.monotonic() >= deadline:
                raise PipelineDeadlineExceeded
            if time.monotonic() >= attempt_end:
                raise TimeoutError("ADK attempt deadline exceeded")
        except Exception as exc:
            if isinstance(exc, PipelineDeadlineExceeded) or time.monotonic() >= deadline:
                raise PipelineDeadlineExceeded from exc
            if has_more and _is_retryable_model_error(exc):
                delay = _RETRY_BACKOFF_SECONDS[min(idx - 1, len(_RETRY_BACKOFF_SECONDS) - 1)]
                if delay >= deadline - time.monotonic():
                    raise PipelineDeadlineExceeded from exc
                logger.warning(
                    "Daily ADK attempt %d failed (%s), preserved=%s; backing off %.1fs before serial fallback.",
                    idx,
                    type(exc).__name__,
                    sorted(checkpoint_state.keys()),
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                continue
            if all(key in checkpoint_state for key, _ in _CHECKPOINT_SCHEMAS):
                logger.warning(
                    "A8 exhausted fallback models (%s); preserving A1-A5 AI outputs and falling back A8 to rules.",
                    type(exc).__name__,
                )
                def finalize_checkpoints(error: Exception = exc) -> DailyPipelineOutputs:
                    _, priced = _build_initial_daily_state(
                        settings, run_meta, snapshot, news_bundle, custom_budget_twd,
                    )
                    return _finalize_daily_outputs(
                        settings=settings, run_meta=run_meta, snapshot=snapshot, news_bundle=news_bundle,
                        mode=mode, state=checkpoint_state, priced=priced, custom_budget_twd=custom_budget_twd,
                        a8_error=error,
                    )

                try:
                    async with asyncio.timeout(max(0, deadline - time.monotonic())):
                        result = await run_sync(finalize_checkpoints)
                except TimeoutError as finalization_timeout:
                    raise PipelineDeadlineExceeded from finalization_timeout
            else:
                raise
        return await audit(result)
    raise RuntimeError("Daily ADK fallback chain exhausted")
