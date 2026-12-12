"""Phase 1 premarket API and shared helpers used by the daily ADK pipeline."""

from __future__ import annotations

import json
import logging
from typing import Any

from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from src.config_loader import AppSettings
from src.schemas.market import MarketSnapshot, NewsItem, RunMetadata
from src.schemas.reports import (
    DailyReportSchema,
    KeyUSMover,
    ScenarioItem,
    TSMADRImplication,
    USLinkageOutput,
)

logger = logging.getLogger(__name__)

APP_NAME = "financial_ai_team"

A1_INSTRUCTION = """你是專精「美股科技股對台股開盤傳導效應」的量化與財經研究員（A1 USLinkageAnalyst）。

以下是本次由確定性工具抓取的唯一權威市場快照（JSON）：
{market_snapshot_json}

以下是去重後的隔夜與早盤財經新聞（JSON）：
{news_bundle_json}

【嚴格規則】
1. 僅能引用上述 market_snapshot_json 與 news_bundle_json 中明確提供的數字與事件，嚴禁憑記憶補充任何未出現的點位、股價或財報數字。
2. 必須區分「大盤指數效應」與「費半 / AI 權值股結構效應」，並評估 TSM ADR 溢折價對台積電 2330 與台股開盤的綜合牽引力。
3. 每項主要漲跌歸因皆須附上對應的 source_id（例如 N001）；若無明確新聞歸因，必須明示「無單一主導新聞，偏向技術面／資金面波動」。
4. 嚴禁輸出買進、賣出或目標價指令；所有回應必須使用繁體中文並嚴格符合指定的輸出 Schema。
"""

A5_INSTRUCTION = """你是「首席策略與劇本合成官（A5 ChiefStrategist）」，負責將研究分析整合為台股盤前早報。

本次執行中繼資料（JSON）：
{run_meta_json}

唯一權威市場快照（JSON）：
{market_snapshot_json}

A1 美股科技連動分析師報告（JSON）：
{us_linkage}

去重新聞清單（JSON）：
{news_bundle_json}

【嚴格規則】
1. 所有提及的收盤點位、漲跌幅、殖利率、匯率與 ADR 溢折價，必須與 market_snapshot_json 完全一致，不可自行估算或改寫。
2. 必須明確點出今日盤面的「核心變數或訊號衝突」（例如費半上漲但美債殖利率同步走高）。
3. scenarios 欄位必須固定提供正好 3 個情境：「基準情境 (Base)」、「樂觀情境 (Bull)」、「風險情境 (Bear)」，各自寫明具體盤中觸發條件、盤勢特徵與觀察族群。
4. 嚴禁使用保證獲利、必漲、無腦買進或投顧喊單語氣，全篇僅作客觀研究輔助。
5. 所有回應必須使用繁體中文，並嚴格符合指定的輸出 Schema。
"""


def build_premarket_adk_agent(
    settings: AppSettings,
    *,
    flash_model_override: str | None = None,
    pro_model_override: str | None = None,
) -> SequentialAgent:
    """Build the Phase 1 Google ADK SequentialAgent (A1 Flash -> A5 Pro)."""
    flash_model = flash_model_override or settings.flash_model
    pro_model = pro_model_override or settings.pro_model
    a1_us_linkage = LlmAgent(
        name="USLinkageAnalyst",
        model=flash_model,
        description="分析隔夜美股四大指數、費半、AI 科技權值股、TSM ADR 溢折價與總經匯率對台股開盤的傳導效應。",
        instruction=A1_INSTRUCTION,
        output_schema=USLinkageOutput,
        output_key="us_linkage",
        generate_content_config=types.GenerateContentConfig(temperature=0.2),
    )

    a5_chief_strategist = LlmAgent(
        name="ChiefStrategist",
        model=pro_model,
        description="彙整美股連動分析、跨市場指標與新聞重點，產出含三情境劇本之盤前早報結構化報告。",
        instruction=A5_INSTRUCTION,
        output_schema=DailyReportSchema,
        output_key="draft_report",
        generate_content_config=types.GenerateContentConfig(temperature=0.3),
    )

    return SequentialAgent(
        name="PremarketDailyReportPipeline",
        description="Phase 1 MVP 盤前早報編排管線（A1 美股連動分析師 -> A5 首席策略合成官）。",
        sub_agents=[a1_us_linkage, a5_chief_strategist],
    )


def _parse_state_model(raw: Any, model_cls: type) -> Any:
    if isinstance(raw, model_cls):
        return raw
    if isinstance(raw, dict):
        return model_cls.model_validate(raw)
    if isinstance(raw, str):
        return model_cls.model_validate_json(raw)
    raise ValueError(f"Unexpected state payload type for {model_cls.__name__}: {type(raw)}")


def _is_retryable_model_error(exc: Exception) -> bool:
    """Return True if an ADK/Gemini error warrants trying a fallback model."""
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc)
    markers = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND", "DEADLINE_EXCEEDED")
    return any(m in msg for m in markers)


async def _run_adk_once(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    flash_model: str,
    pro_model: str,
    attempt_idx: int,
) -> tuple[USLinkageOutput, DailyReportSchema]:
    pipeline = build_premarket_adk_agent(
        settings,
        flash_model_override=flash_model,
        pro_model_override=pro_model,
    )
    session_service = InMemorySessionService()

    initial_state = {
        "run_meta_json": run_meta.model_dump_json(indent=2),
        "market_snapshot_json": snapshot.model_dump_json(indent=2),
        "news_bundle_json": json.dumps(
            [n.model_dump() for n in news_bundle],
            ensure_ascii=False,
            indent=2,
        ),
    }

    session = await session_service.create_session(
        app_name=APP_NAME,
        user_id="scheduler",
        session_id=f"{run_meta.run_id}-try{attempt_idx}",
        state=initial_state,
    )

    runner = Runner(
        app_name=APP_NAME,
        agent=pipeline,
        session_service=session_service,
    )

    trigger_msg = types.Content(
        role="user",
        parts=[
            types.Part(
                text=f"請根據 session state 中的市場快照與新聞，產出 {run_meta.trade_date_tst} 的台股盤前美股連動早報。"
            )
        ],
    )

    async for event in runner.run_async(
        user_id="scheduler",
        session_id=session.id,
        new_message=trigger_msg,
    ):
        if event.author:
            logger.info("ADK event from %s (final=%s)", event.author, event.is_final_response())

    final_session = await session_service.get_session(
        app_name=APP_NAME,
        user_id="scheduler",
        session_id=session.id,
    )
    if final_session is None:
        raise RuntimeError("ADK session unexpectedly missing after pipeline run.")

    us_linkage = _parse_state_model(final_session.state.get("us_linkage"), USLinkageOutput)
    draft_report = _parse_state_model(final_session.state.get("draft_report"), DailyReportSchema)
    return us_linkage, draft_report


async def run_adk_premarket_team(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
) -> tuple[USLinkageOutput, DailyReportSchema] | None:
    """Execute the Google ADK premarket SequentialAgent with model fallback on 503/429/404."""
    if snapshot.data_status == "UNASSESSABLE":
        return None
    if not settings.gemini_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY 未設定。請於 .env 或環境變數提供金鑰，或使用 --mock 進行離線驗證。"
        )

    raw_pairs = [
        (settings.flash_model, settings.pro_model),
        ("gemini-3.5-flash", settings.pro_model),
        ("gemini-3.1-flash-lite", "gemini-3.5-flash"),
        ("gemini-3.6-flash", "gemini-3.6-flash"),
    ]
    model_pairs: list[tuple[str, str]] = []
    for pair in raw_pairs:
        if pair not in model_pairs:
            model_pairs.append(pair)

    last_exc: Exception | None = None
    for idx, (flash_m, pro_m) in enumerate(model_pairs, start=1):
        try:
            if idx > 1:
                logger.warning(
                    "Retrying ADK premarket pipeline with fallback models (A1=%s, A5=%s)...",
                    flash_m,
                    pro_m,
                )
            return await _run_adk_once(
                settings=settings,
                run_meta=run_meta,
                snapshot=snapshot,
                news_bundle=news_bundle,
                flash_model=flash_m,
                pro_model=pro_m,
                attempt_idx=idx,
            )
        except Exception as exc:
            last_exc = exc
            if idx < len(model_pairs) and _is_retryable_model_error(exc):
                logger.warning(
                    "ADK attempt %d (A1=%s, A5=%s) hit retryable model error: %s",
                    idx,
                    flash_m,
                    pro_m,
                    str(exc)[:200],
                )
                continue
            raise

    assert last_exc is not None
    raise last_exc


def run_mock_premarket_team(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
) -> tuple[USLinkageOutput, DailyReportSchema] | None:
    """Deterministic offline synthesizer matching ADK output schemas for --mock and CI tests."""
    if snapshot.data_status == "UNASSESSABLE":
        return None
    sox = snapshot.us_indices.get("^SOX")
    nvda = snapshot.us_tech_bellwethers.get("NVDA")
    tsm = snapshot.us_tech_bellwethers.get("TSM")
    us10y = snapshot.macro_indicators.get("^TNX")
    vix = snapshot.macro_indicators.get("^VIX")
    fx = snapshot.macro_indicators.get("TWD=X")

    sox_pct = sox.change_pct if sox and sox.change_pct is not None else 0.0
    nvda_pct = nvda.change_pct if nvda and nvda.change_pct is not None else 0.0
    tsm_pct = tsm.change_pct if tsm and tsm.change_pct is not None else 0.0
    prem = snapshot.tsm_adr.premium_pct

    if sox_pct >= 0.8:
        regime = "risk_on"
        bias = "偏多"
    elif sox_pct <= -0.8:
        regime = "risk_off"
        bias = "偏空"
    else:
        regime = "neutral"
        bias = "中性"

    source_ids = [n.source_id for n in news_bundle[:3]]
    cite_label = "、".join(source_ids[:2]) if source_ids else "市場快照"

    def _move_tone(pct: float, pos_text: str, neg_text: str, flat_text: str) -> str:
        if pct >= 0.5:
            return pos_text
        if pct <= -0.5:
            return neg_text
        return flat_text

    us10y_close = f"{us10y.close:.2f}%" if us10y and us10y.close is not None else "N/A"
    us10y_trend = (
        "走升"
        if us10y and us10y.change is not None and us10y.change > 0
        else ("回落" if us10y and us10y.change is not None and us10y.change < 0 else "持平")
    )
    vix_close = f"{vix.close:.2f}" if vix and vix.close is not None else "N/A"
    fx_close = f"{fx.close:.3f}" if fx and fx.close is not None else "N/A"

    sox_tone = _move_tone(sox_pct, "強勢走高", "承壓回檔", "區間震盪")
    nvda_driver = _move_tone(
        nvda_pct,
        "北美雲端 AI 基礎建設買盤與情緒支撐股價走揚",
        "AI 權值與高估值半導體族群面臨獲利調節與避險賣壓",
        "AI 權值股高檔整理，市場靜待後續基本面與總經催化",
    )
    tsm_driver = _move_tone(
        tsm_pct,
        "隨費半走強，ADR 表現提供台積電早盤正向參考",
        "隨費半承壓拉回，ADR 走弱對台積電早盤形成測試壓力",
        "ADR 波動有限，台積電早盤以平盤附近量價表現為觀察核心",
    )

    if regime == "risk_on":
        one_line_us = (
            f"費半 {sox_pct:+.2f}% 與 AI 權值股走強（NVDA {nvda_pct:+.2f}%），"
            f"10 年期美債殖利率{us10y_trend}至 {us10y_close}。"
        )
        key_conflict = (
            "隔夜費半與 AI 龍頭偏強，但仍須留意美債殖利率水位與早盤開高後量能是否跟上及權值股獲利調節。"
        )
        base_trigger = "早盤隨美股開高後，開盤 30 分鐘預估成交量溫和且台幣匯率維持平穩"
        base_behavior = "加權指數於高檔區間震盪消化獲利了結賣壓，資金在權值電子與 AI 伺服器次族群間輪動"
        bull_trigger = "權值股穩守早盤缺口，且櫃買中小型指數（OTC）同步翻紅放量上攻"
        bear_trigger = "開盤爆量留長上影線、跌破早盤低點，或盤中美股電子盤期貨（NQ=F）急挫"
    elif regime == "risk_off":
        one_line_us = (
            f"費半重挫／回檔 {sox_pct:+.2f}%、科技權值承壓（NVDA {nvda_pct:+.2f}%），"
            f"10 年期美債殖利率{us10y_trend}至 {us10y_close}、VIX 報 {vix_close}。"
        )
        key_conflict = (
            "隔夜費半與科技權值明顯回檔，須緊盯台積電早盤開低後的低接承接力道、台幣是否續貶及外資賣壓擴散風險。"
        )
        base_trigger = "早盤反映費半跌勢開低後，開盤 30 分鐘量能未失控放大且台幣匯率趨穩"
        base_behavior = "加權指數回測支撐區間並震盪換手，電子權值承壓而資金部分轉向高息或防禦族群"
        bull_trigger = "早盤開低走高迅速收復開盤缺口，且台積電與櫃買中小型指數（OTC）同步翻紅止跌"
        bear_trigger = "早盤開低後帶量續跌破前低，或盤中美股電子盤期貨（NQ=F）續挫伴隨 USD/TWD 急貶"
    else:
        one_line_us = (
            f"費半 {sox_pct:+.2f}%、NVDA {nvda_pct:+.2f}% 呈現區間整理，"
            f"10 年期美債殖利率{us10y_trend}至 {us10y_close}。"
        )
        key_conflict = (
            "隔夜美股與半導體指標方向分化，早盤缺乏單邊推力，觀察權值股表態與盤中成交量能變化。"
        )
        base_trigger = "早盤平盤附近開出，權值電子與傳產金融維持溫和輪動"
        base_behavior = "加權指數維持區間整理，由個股題材與財報／營收消息主導短線表現"
        bull_trigger = "台積電與 AI 伺服器族群盤中放量轉強，帶動加權與櫃買指數同步突破早盤高點"
        bear_trigger = "量能萎縮且權值股走弱跌破早盤低點，或美債殖利率／美元指數盤中急拉"

    us_linkage = USLinkageOutput(
        us_market_regime=regime,  # type: ignore[arg-type]
        sox_and_ai_summary=(
            f"費城半導體指數{sox_tone} {sox_pct:+.2f}%、NVIDIA 變動 {nvda_pct:+.2f}%，"
            f"反映隔夜北美半導體與 AI 權值族群風險偏好呈現 {regime} 格局（來源：{cite_label}）。"
        ),
        tsm_adr_implication=TSMADRImplication(
            adr_change_pct=tsm_pct,
            premium_pct=prem,
            tw_2330_opening_bias=bias,  # type: ignore[arg-type]
            reasoning=f"TSM ADR 變動 {tsm_pct:+.2f}%，{snapshot.tsm_adr.note}，對台積電 2330 與加權指數早盤具{bias}牽引。",
        ),
        macro_rates_fx_pressure=(
            f"10 年期美債殖利率報 {us10y_close}（{us10y_trend}）、"
            f"VIX 報 {vix_close}、USD/TWD 報 {fx_close}，"
            "需持續關注利率、波動率與匯率變化對外資部位的邊際影響。"
        ),
        key_us_movers=[
            KeyUSMover(
                ticker="NVDA",
                change_pct=nvda_pct,
                driver=nvda_driver,
                tw_linked_group="AI 伺服器 ODM / 散熱 / CoWoS",
                source_ids=source_ids[:1],
            ),
            KeyUSMover(
                ticker="TSM",
                change_pct=tsm_pct,
                driver=tsm_driver,
                tw_linked_group="晶圓代工與台股權值",
                source_ids=source_ids[:1],
            ),
        ],
        data_gaps=snapshot.data_gaps,
    )

    level_labels = {
        "L0": "平靜",
        "L1": "低度波動",
        "L2": "中度警戒",
        "L3": "高度動盪",
        "L4": "極端系統性衝擊",
    }
    alert_level = snapshot.baseline_alert_level
    degraded_suffix = (
        f"（註：本次為 LLM 降級規則簡報，原因：{run_meta.llm_degraded_reason or 'ADK 暫時不可用'}）"
        if run_meta.is_llm_degraded
        else ""
    )
    report = DailyReportSchema(
        trade_date_tst=run_meta.trade_date_tst,
        alert_level=alert_level,
        tsi_score=snapshot.baseline_tsi_score,
        regime_label=level_labels[alert_level],
        one_line_us_summary=one_line_us,
        one_line_tw_opening_bias=(
            f"TSM ADR 變動 {tsm_pct:+.2f}%（{snapshot.tsm_adr.note}），台股早盤呈現{bias}開盤觀察架構。"
        ),
        key_conflict_or_watchpoint=key_conflict,
        sox_and_ai_analysis=us_linkage.sox_and_ai_summary,
        ai_supply_chain_notes=[
            f"晶圓代工與先進封裝（2330/3711/CoWoS 設備）：關注 TSM ADR {tsm_pct:+.2f}% 對早盤資金承接或調節力道（來源：{cite_label}）。",
            f"AI 伺服器 ODM 與散熱（2317/2382/3017）：對照 NVDA {nvda_pct:+.2f}% 走勢，觀察開盤後 30 分鐘量能與族群抗跌／續強表現（來源：{cite_label}）。",
        ],
        active_risk_summary=(
            f"目前基準動盪指數 TSI 為 {snapshot.baseline_tsi_score}/100（{alert_level} {level_labels[alert_level]}）；"
            + (
                f"觸發異常旗標：{', '.join(snapshot.anomaly_flags)}。"
                if snapshot.anomaly_flags
                else "跨市場波動指標（VIX、殖利率、日圓）暫無極端系統性失序訊號。"
            )
            + degraded_suffix
        ),
        macro_calendar_watch=[
            "持續關注美國通膨數據（CPI/PCE）與聯準會官員公開談話時程（台北時間晚間 20:30–22:00 區間）。",
            "留意台積電與北美雲端巨頭後續資本支出與法說會展望更新。",
        ],
        scenarios=[
            ScenarioItem(
                scenario_type="基準情境 (Base)",
                trigger_condition=base_trigger,
                expected_behavior=base_behavior,
                watch_indicators_and_sectors="台積電（2330）開盤缺口與量能、AI 伺服器 ODM（2317/2382）、散熱與 CCL 族群",
            ),
            ScenarioItem(
                scenario_type="樂觀情境 (Bull)",
                trigger_condition=bull_trigger,
                expected_behavior="內外資風險偏好回溫，資金由半導體權值擴散至先進封裝設備與高速傳輸族群",
                watch_indicators_and_sectors="先進封裝設備（3131/3583）、高速傳輸與網通（2383/2345）、半導體 ETF（00891）",
            ),
            ScenarioItem(
                scenario_type="風險情境 (Bear)",
                trigger_condition=bear_trigger,
                expected_behavior="短線風險承受度降溫，高估值 AI 次族群面臨回吐壓力，盤面轉向防禦觀望",
                watch_indicators_and_sectors="VIX 與 NQ=F 盤中變化、USD/TWD 急貶訊號、高息與美債防禦型 ETF（00878/00679B）",
            ),
        ],
        cited_source_ids=source_ids,
    )
    return us_linkage, report
