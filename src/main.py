"""台股早报、晚报与市场动荡哨兵入口。"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import logging
import os
import re
import sys
from dataclasses import replace
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Callable, TypeVar

from src.agents.daily_team import DailyPipelineOutputs, run_adk_daily_team, run_rule_based_daily_team
from src.agents.sentinel_team import run_adk_sentinel, run_rule_based_sentinel
from src.calculators.market_metrics import is_taiwan_trading_day
from src.calculators.paper_tracker import (
    build_paper_eval_summary, evaluate_paper_ledger, load_paper_ledger, mock_paper_inputs,
    record_paper_strategies, save_paper_week,
)
from src.calculators.sentinel_filter import evaluate_sentinel_prefilter
from src.calculators.sentinel_state import (
    evaluate_cooldown_and_cap, load_alerts_seen, load_recent_pushed_alerts, record_pushed_alert, save_alerts_seen,
)
from src.collectors.market_data import (
    build_mock_sentinel_snapshot, build_mock_snapshot, collect_market_snapshot, collect_sentinel_snapshot,
    fetch_tw_ohlc_history, persist_market_snapshot,
)
from src.collectors.news_rss import build_mock_news, build_mock_sentinel_news, collect_rss_news
from src.config_loader import PROJECT_ROOT, TAIPEI_TZ, AppSettings, PipelineDeadlineExceeded, load_settings, load_yaml, now_taipei
from src.pipeline_deadline import run_sync
from src.publishers.archive_bundle import (
    PAPER_LEDGER_PATH, PAPER_SUMMARY_PATH, SENTINEL_REPORT_PATH, paper_report_relative_path, paper_week_label,
)
from src.publishers.dashboard import render_dashboard_markdown, write_dashboard_markdown
from src.publishers.markdown_renderer import (
    alert_output_path,
    is_degraded_report_file,
    is_unassessable_report_file,
    render_postmarket_markdown,
    render_premarket_markdown,
    render_sentinel_alert_markdown,
    render_unassessable_markdown,
    render_weekly_eval_markdown,
    report_output_path,
    save_report_markdown,
    save_sentinel_alert_markdown,
    save_weekly_eval_markdown,
    weekly_eval_output_path,
)
from src.publishers.webhooks import send_notifications, send_sentinel_notifications, send_weekly_eval_notifications
from src.schemas.market import MarketSnapshot, NewsItem, RSSCollection, RSSHealth, RunMetadata
from src.schemas.reports import AuditSummary, NotificationPayload, NotificationResult, PublishRecord
from src.schemas.sentinel import AlertsSeenState
from src.schemas.strategy import DailyMode

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Avoid leaking Discord Webhook URLs / Telegram Bot tokens in httpx INFO logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("financial.main")
PREMARKET_WINDOW_START = time(6, 30)
PREMARKET_CUTOFF = time(8, 45)
POSTMARKET_WINDOW_START = time(15, 0)
POSTMARKET_WINDOW_END = time(22, 0)
POSTMARKET_RSS_CUTOFF = time(16, 25)
DEADLINE_REASON = "管線總時間預算已達規則保底預留區間，停止遠端工作並改用確定性規則"
_Result = TypeVar("_Result")


def _render_options(renderer: Callable[..., str], **options: object) -> dict[str, object]:
    # 旧版渲染包装器可能只转发位置参数。
    parameters = inspect.signature(renderer).parameters.values()
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return options
    return {
        parameter.name: options[parameter.name]
        for parameter in parameters
        if parameter.name in options and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
        )
    }


async def _bounded_call(call: Callable[[], _Result], deadline: float) -> _Result:
    """Stop waiting for synchronous network I/O without blocking asyncio shutdown."""
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise PipelineDeadlineExceeded
    timeout = asyncio.timeout(remaining)
    try:
        async with timeout:
            return await run_sync(call)
    except TimeoutError as exc:
        if timeout.expired():
            raise PipelineDeadlineExceeded from exc
        raise


async def _collect_news(settings: AppSettings, cutoff: datetime, deadline: float) -> RSSCollection:
    collector = collect_rss_news
    try:
        params = inspect.signature(collector).parameters
        options = {key: value for key, value in {"cutoff": cutoff, "deadline": deadline}.items() if key in params}
        result = await _bounded_call(lambda: collector(settings, **options), deadline)
        if isinstance(result, list):
            return RSSCollection(news=result, health=RSSHealth(status="HEALTHY"))
        return result
    except Exception as exc:
        logger.warning("RSS news collection failed (%s).", type(exc).__name__)
        feeds = settings.rss_sources.get("feeds", [])
        return RSSCollection(health=RSSHealth(
            status="FAILED", total_feeds=len(feeds), failed_feeds=[feed["name"] for feed in feeds],
        ))


async def _collect_sentinel_inputs(
    settings: AppSettings, target_date: date, now: datetime, deadline: float,
) -> tuple[MarketSnapshot, list[NewsItem]]:
    collection_deadline = min(deadline, monotonic() + 13)
    cutoff = min(now, datetime.combine(target_date, time.max, TAIPEI_TZ))
    lookback = settings.thresholds.get("sentinel", {}).get("lookback_hours", 6)
    market, rss = await asyncio.gather(
        _bounded_call(lambda: collect_sentinel_snapshot(settings, target_date.isoformat()), collection_deadline),
        _bounded_call(
            lambda: collect_rss_news(settings, cutoff=cutoff, deadline=collection_deadline - 0.5, lookback_hours=lookback),
            collection_deadline,
        ),
        return_exceptions=True,
    )
    if isinstance(market, BaseException):
        logger.warning("哨兵行情采集失败（%s）", type(market).__name__)
        market = MarketSnapshot(
            captured_at_tst=now.strftime("%Y-%m-%d %H:%M"),
            data_status="UNASSESSABLE",
            data_gaps=["核心行情暫不可用"],
        )
    if isinstance(rss, BaseException):
        logger.warning("哨兵 RSS 采集失败（%s）", type(rss).__name__)
        rss = RSSCollection(health=RSSHealth(status="FAILED"))
    _apply_rss_health(market, rss.health)
    return market, rss.news


async def _run_sentinel(
    trade_date_str: str | None = None, force: bool = False, dry_run: bool = False, mock: bool = False,
    mock_scenario: str = "l3", *, skip_notify: bool = False, notification_payload_path: Path | None = None,
) -> PublishRecord:
    started = monotonic()
    settings = load_settings()
    deadline = started + settings.pipeline_total_deadline_seconds
    remote_deadline = deadline - settings.pipeline_fallback_reserve_seconds
    now = now_taipei().astimezone(TAIPEI_TZ)
    target_date = date.fromisoformat(trade_date_str) if trade_date_str else now.date()
    trade_date = target_date.isoformat()
    if mock:
        snapshot = build_mock_sentinel_snapshot(settings, trade_date, mock_scenario)
        news = build_mock_sentinel_news(trade_date, mock_scenario)
        now = datetime.fromisoformat(snapshot.captured_at_tst).replace(tzinfo=TAIPEI_TZ)
    else:
        snapshot, news = await _collect_sentinel_inputs(settings, target_date, now, remote_deadline)
    if (
        snapshot.data_status == "UNASSESSABLE" and not news
        and snapshot.rss_health is not None and snapshot.rss_health.status == "FAILED"
    ):
        logger.warning("行情和 RSS 均不可用，结束本轮哨兵扫描")

    prefilter = evaluate_sentinel_prefilter(snapshot, news, settings.thresholds)
    if not prefilter.triggered:
        logger.info("哨兵初筛未命中，消耗 0 LLM Token")
        return PublishRecord(markdown_path="", dry_run=dry_run, skip_reason="初篩未命中（0 LLM Token）")
    logger.info("哨兵初筛命中：%s", "、".join(prefilter.reasons))

    if not mock:
        now = now_taipei().astimezone(TAIPEI_TZ)
    run_meta = RunMetadata(
        run_id=f"sentinel-{trade_date}-{now:%H%M%S}", mode="sentinel", trade_date_tst=trade_date,
        generated_at_tst=f"{now:%Y-%m-%d %H:%M}", is_mock=mock,
    )
    if mock:
        alert = run_rule_based_sentinel(settings, run_meta, snapshot, news, prefilter)
    else:
        alert = await run_adk_sentinel(settings, run_meta, snapshot, news, prefilter, deadline=remote_deadline)
    logger.info(
        "哨兵评估结果 %s，TSI %d，模型层级 %s，传闻封顶 %s",
        alert.alert_level, alert.tsi_score, alert.model_tier_used, alert.is_rumor_capped,
    )
    if not alert.trigger_push_alert:
        return PublishRecord(markdown_path="", dry_run=dry_run, skip_reason="BELOW_THRESHOLD")
    state = AlertsSeenState() if mock else load_alerts_seen()
    decision = evaluate_cooldown_and_cap(alert, state, now, settings.thresholds, force=force)
    logger.info("哨兵状态裁决 %s", decision.action)
    if not decision.should_push:
        return PublishRecord(markdown_path="", dry_run=dry_run, skip_reason=decision.action)
    if decision.is_escalation:
        alert.is_escalation_update = True
        alert.escalation_reason = decision.reason
    path = alert_output_path(alert.detected_at_tst, alert.alert_level, alert.event_slug)
    relative_path = f"reports/alerts/{path.parent.parent.name}/{path.parent.name}/{path.name}"
    markdown = render_sentinel_alert_markdown(run_meta, snapshot, alert, news)
    if dry_run or mock:
        logger.info("哨兵预览已渲染 %d 字符", len(markdown))
        return PublishRecord(markdown_path=str(path), dry_run=dry_run, skip_reason="預覽模式")

    report_digest = sha256(markdown.encode("utf-8")).hexdigest()
    if path.exists() and sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest() != report_digest:
        return PublishRecord(
            markdown_path="", status="failed", errors=["警訊路徑已有不同內容，請使用下一分鐘的偵測時間"],
        )
    save_sentinel_alert_markdown(markdown, alert.detected_at_tst, alert.alert_level, alert.event_slug)
    updated = record_pushed_alert(state, alert, relative_path, now)
    save_alerts_seen(updated, retention_days=settings.thresholds.get("sentinel", {}).get("state_retention_days", 7), now=now)
    payload = NotificationPayload(
        relative_report_path=relative_path, report_sha256=report_digest, run_meta=run_meta, snapshot=snapshot, alert=alert,
    )
    if skip_notify:
        payload_path = notification_payload_path or PROJECT_ROOT / "cache" / "report-bundle" / "notification.json"
        _write_notification_payload(payload_path, payload)
        return PublishRecord(
            markdown_path=str(path), notification_payload_path=str(payload_path), skip_reason="等待警訊歸檔",
        )
    result = await _deliver_notification(settings, payload, deadline, dry_run=False)
    return PublishRecord(markdown_path=str(path), **result.model_dump())


def _apply_rss_health(snapshot: MarketSnapshot, health: RSSHealth) -> None:
    snapshot.rss_health = health
    if health.status != "HEALTHY":
        missing = "、".join(health.failed_feeds) or "來源摘要不可用"
        snapshot.data_gaps.insert(
            0, f"RSS 新聞抓取異常（{health.status}，成功 {health.succeeded_feeds}/{health.total_feeds} 路）｜{missing}",
        )
        if snapshot.data_status == "HEALTHY":
            snapshot.data_status = "DEGRADED"


def _report_window_skip_reason(
    mode: DailyMode,
    now: datetime,
    *,
    target_date: date | None = None,
    force: bool,
    mock: bool,
    dry_run: bool,
    enforce_postmarket_window: bool = True,
) -> str | None:
    if force or mock or dry_run:
        return None
    local = now.astimezone(TAIPEI_TZ)
    if target_date is not None and target_date > local.date():
        return f"目標交易日 {target_date.isoformat()} 尚未到達（Asia/Taipei，當下 {local:%Y-%m-%d %H:%M}）"
    same_day = target_date is None or target_date == local.date()
    if mode == "premarket":
        if local.time() >= PREMARKET_CUTOFF:
            return f"已達盤前推播截止 {PREMARKET_CUTOFF:%H:%M}（Asia/Taipei，當下 {local:%Y-%m-%d %H:%M}）"
        if same_day and local.time() < PREMARKET_WINDOW_START:
            return f"尚未達盤前執行視窗起始 {PREMARKET_WINDOW_START:%H:%M}（Asia/Taipei，當下 {local:%Y-%m-%d %H:%M}）"
    elif mode == "postmarket" and enforce_postmarket_window and same_day:
        if local.time() < POSTMARKET_WINDOW_START:
            return f"尚未達盤後執行視窗起始 {POSTMARKET_WINDOW_START:%H:%M}（Asia/Taipei，當下 {local:%Y-%m-%d %H:%M}）"
        if local.time() >= POSTMARKET_WINDOW_END:
            return f"已達盤後執行視窗截止 {POSTMARKET_WINDOW_END:%H:%M}（Asia/Taipei，當下 {local:%Y-%m-%d %H:%M}）"
    return None


async def run_adk_premarket_team(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    custom_budget_twd: int | None = None,
    *,
    deadline: float | None = None,
) -> DailyPipelineOutputs | None:
    """Preserve the CLI's premarket injection point and run the daily team."""
    return await run_adk_daily_team(settings, run_meta, snapshot, news_bundle, custom_budget_twd, deadline=deadline)


async def run_premarket(
    trade_date_str: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    mock: bool = False,
    ignore_holiday: bool = False,
    budget_twd: int | None = None,
) -> PublishRecord:
    return await _run_daily("premarket", trade_date_str, force, dry_run, mock, ignore_holiday, budget_twd)


async def run_postmarket(
    trade_date_str: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    mock: bool = False,
    ignore_holiday: bool = False,
    budget_twd: int | None = None,
) -> PublishRecord:
    return await _run_daily("postmarket", trade_date_str, force, dry_run, mock, ignore_holiday, budget_twd)


async def _run_daily(
    mode: DailyMode,
    trade_date_str: str | None,
    force: bool,
    dry_run: bool,
    mock: bool,
    ignore_holiday: bool,
    budget_twd: int | None,
    *,
    skip_notify: bool = False,
    notification_payload_path: Path | None = None,
) -> PublishRecord:
    started = monotonic()
    if budget_twd is not None and budget_twd <= 0:
        raise ValueError("自訂預算須大於 0 元")
    settings = load_settings()
    deadline = started + settings.pipeline_total_deadline_seconds
    remote_deadline = deadline - settings.pipeline_fallback_reserve_seconds
    now = now_taipei().astimezone(TAIPEI_TZ)
    target_date = (
        date.fromisoformat(trade_date_str) if trade_date_str else now.date()
    )
    trade_date_tst = target_date.isoformat()
    out_path = report_output_path(trade_date_tst, mode=mode)

    is_trading = is_taiwan_trading_day(target_date, settings.thresholds)
    if is_trading is None:
        reason = f"缺少 {target_date.year} 年台股休市日曆，無法確認 {trade_date_tst} 是否為交易日"
        if not (ignore_holiday or mock):
            return PublishRecord(markdown_path="", dry_run=dry_run, status="failed", errors=[reason])
        logger.warning("%s，依 %s 繼續執行。", reason, "--mock" if mock else "--ignore-holiday")
    elif not is_trading and not (ignore_holiday or mock):
        reason = f"{trade_date_tst} 台股休市"
        logger.info("%s，跳過推播。", reason)
        return PublishRecord(markdown_path="", dry_run=dry_run, skipped_idempotent=True, skip_reason=reason)

    skip_reason = _report_window_skip_reason(
        mode, now, target_date=target_date, force=force, mock=mock, dry_run=dry_run,
    )
    if skip_reason:
        logger.info("%s，跳過推播。", skip_reason)
        return PublishRecord(markdown_path="", dry_run=dry_run, skip_reason=skip_reason)

    # Idempotency guard: prevent duplicate generation/push on the same trading day.
    # Allow live runs to automatically upgrade degraded reports or retry unassessable ones.
    existing_report = not dry_run and not force and out_path.exists()
    existing_is_degraded = existing_report and is_degraded_report_file(out_path)
    existing_is_unassessable = existing_report and is_unassessable_report_file(out_path)
    if existing_report:
        can_upgrade_degraded = (
            existing_is_degraded and not mock and bool(settings.gemini_api_key)
        )
        can_retry_unassessable = existing_is_unassessable and not mock
        if not (can_upgrade_degraded or can_retry_unassessable):
            logger.info(
                "Report already exists at %s (degraded=%s, unassessable=%s; use --force to regenerate).",
                out_path,
                existing_is_degraded,
                existing_is_unassessable,
            )
            return PublishRecord(
                markdown_path=str(out_path),
                dry_run=dry_run,
                skipped_idempotent=True,
            )
        if existing_is_unassessable:
            logger.info(
                "Existing report at %s is UNASSESSABLE; attempting automatic retry with fresh data.",
                out_path,
            )
        else:
            logger.info(
                "Existing report at %s is an LLM-degraded report; attempting automatic upgrade with live ADK.",
                out_path,
            )

    run_meta = RunMetadata(
        run_id=f"{mode}-{trade_date_tst}-{now.strftime('%H%M%S')}",
        mode=mode,
        trade_date_tst=trade_date_tst,
        generated_at_tst=now.strftime("%Y-%m-%d %H:%M"),
        is_tw_holiday=is_trading is False,
        is_mock=mock,
    )

    # Diagnostic only: log presence booleans, never secret values.
    logger.info(
        "Config: gemini_key_present=%s flash_model=%s pro_model=%s mock=%s dry_run=%s",
        bool(settings.gemini_api_key),
        settings.flash_model,
        settings.pro_model,
        mock,
        dry_run,
    )

    outputs: DailyPipelineOutputs | None = None
    if mock:
        logger.info("Running in --mock mode (offline deterministic data & synthesizer).")
        snapshot = build_mock_snapshot(settings, trade_date_tst, mode=mode)
        news_bundle = build_mock_news(trade_date_tst)
        outputs = run_rule_based_daily_team(settings, run_meta, snapshot, news_bundle, budget_twd)
    else:
        logger.info("Collecting zero-cost market snapshot and RSS news...")
        # Never fabricate prices on live runs: let unrecoverable market snapshot errors fail fast.
        # Legacy injected collectors accept settings and mode only.
        collector = collect_market_snapshot
        collector_options = inspect.signature(collector).parameters
        options = {
            key: value for key, value in {
                "trade_date_tst": trade_date_tst, "persist_history": not dry_run, "use_cache": not dry_run,
                "defer_persistence": True,
            }.items() if key in collector_options
        }
        report_cutoff = datetime.combine(
            target_date, PREMARKET_CUTOFF if mode == "premarket" else POSTMARKET_RSS_CUTOFF, TAIPEI_TZ,
        )
        try:
            snapshot = await _bounded_call(lambda: collector(settings, mode=mode, **options), remote_deadline)
        except PipelineDeadlineExceeded:
            snapshot = MarketSnapshot(captured_at_tst=run_meta.generated_at_tst, data_gaps=[DEADLINE_REASON])
        else:
            if not dry_run and "defer_persistence" in collector_options:
                persist_market_snapshot(settings, snapshot, mode, trade_date_tst)
        rss = await _collect_news(settings, min(now, report_cutoff), remote_deadline)
        news_bundle = rss.news
        _apply_rss_health(snapshot, rss.health)
        logger.info(
            "Collected snapshot (status=%s, gaps=%d) and %d deduplicated news items.",
            snapshot.data_status,
            len(snapshot.data_gaps),
            len(news_bundle),
        )

        degraded_reason = ""
        if snapshot.data_status == "UNASSESSABLE":
            logger.warning("關鍵行情資料不足／不可評估，跳過行情研判及定額試算。")
        elif monotonic() >= remote_deadline:
            degraded_reason = DEADLINE_REASON
        elif not settings.gemini_api_key:
            degraded_reason = (
                "未設定 GEMINI_API_KEY / VERTEX_API_KEY，改以真實數據搭配規則引擎產出降級簡報"
            )
            logger.warning(
                "No Gemini/Vertex API key found in environment. "
                "Set GEMINI_API_KEY (Google AI Studio, AIza... or AQ....) or "
                "VERTEX_API_KEY (Vertex AI) to enable full ADK analysis. "
                "Falling back to LLM-degraded deterministic brief with real collected data."
            )
        else:
            try:
                team = run_adk_premarket_team if mode == "premarket" else run_adk_daily_team
                budget_options = {"custom_budget_twd": budget_twd} if budget_twd is not None else {}
                if "deadline" in inspect.signature(team).parameters:
                    budget_options["deadline"] = remote_deadline
                timeout = asyncio.timeout(max(0, remote_deadline - monotonic()))
                try:
                    async with timeout:
                        result = await team(
                            settings=settings, run_meta=run_meta, snapshot=snapshot, news_bundle=news_bundle,
                            **budget_options,
                        )
                except TimeoutError as exc:
                    if timeout.expired():
                        raise PipelineDeadlineExceeded from exc
                    raise
                if isinstance(result, tuple):
                    # Phase 1 integrations may supply only the original report pair.
                    fallback = run_rule_based_daily_team(settings, run_meta, snapshot, news_bundle, budget_twd)
                    assert fallback is not None
                    outputs = replace(fallback, us_linkage=result[0], report=result[1], audit_summary=None)
                else:
                    outputs = result
            except PipelineDeadlineExceeded:
                degraded_reason = DEADLINE_REASON
            except Exception as exc:
                degraded_reason = (
                    f"Gemini ADK 呼叫失敗（{type(exc).__name__}），改以真實數據搭配規則引擎產出降級簡報"
                )
                logger.warning("ADK pipeline failed (%s); using the deterministic brief.", type(exc).__name__)

        if degraded_reason:
            if os.getenv("GITHUB_ACTIONS", "").lower() == "true":
                print(f"::warning title=LLM Degraded Mode::{degraded_reason}")
            if existing_is_degraded and not force and not dry_run:
                logger.warning(
                    "Automatic upgrade attempt also failed; keeping existing degraded report at %s without duplicate push.",
                    out_path,
                )
                return PublishRecord(
                    markdown_path=str(out_path),
                    dry_run=dry_run,
                    skipped_idempotent=True,
                )
            run_meta.is_llm_degraded = True
            run_meta.llm_degraded_reason = degraded_reason
            outputs = run_rule_based_daily_team(settings, run_meta, snapshot, news_bundle, budget_twd)

    recent_alerts = None if mock else load_recent_pushed_alerts(now)
    if snapshot.data_status == "UNASSESSABLE":
        if (existing_is_unassessable or existing_is_degraded) and not force and not dry_run:
            logger.warning(
                "Retry produced UNASSESSABLE data; keeping existing report at %s without duplicate push.",
                out_path,
            )
            return PublishRecord(
                markdown_path=str(out_path),
                dry_run=dry_run,
                skipped_idempotent=True,
            )
        markdown = render_unassessable_markdown(
            run_meta, snapshot, **_render_options(render_unassessable_markdown, recent_alerts=recent_alerts),
        )
    elif outputs is None:
        raise RuntimeError("可評估的行情缺少分析結果")
    elif mode == "postmarket":
        markdown = render_postmarket_markdown(
            run_meta, snapshot, outputs.us_linkage, outputs.tw_chips, outputs.supply_chain,
            outputs.report, outputs.strategy_output, news_bundle,
            **_render_options(render_postmarket_markdown, audit_summary=outputs.audit_summary, recent_alerts=recent_alerts),
        )
    else:
        markdown = render_premarket_markdown(
            run_meta, snapshot, outputs.us_linkage, outputs.report, news_bundle,
            outputs.tw_chips, outputs.supply_chain, outputs.strategy_output,
            **_render_options(render_premarket_markdown, audit_summary=outputs.audit_summary, recent_alerts=recent_alerts),
        )

    saved_path = out_path
    if not dry_run:
        saved_path = save_report_markdown(markdown, trade_date_tst, mode=mode)
        logger.info("Saved %s Markdown report to %s", mode, saved_path)
        strategy = outputs.strategy_output if outputs else None
        synthetic_prices = any(
            quote.source == "mock"
            for bucket in (snapshot.tw_market.ai_supply_chain, snapshot.tw_market.core_etfs, snapshot.tw_benchmarks)
            for quote in bucket.values()
        )
        if (
            not (mock or synthetic_prices) and strategy is not None
            and strategy.mode == mode and strategy.trade_date_tst == trade_date_tst
        ):
            try:
                record_paper_strategies(
                    strategy, outputs.report.alert_level, path=PROJECT_ROOT / PAPER_LEDGER_PATH,
                )
            except (OSError, ValueError) as exc:
                logger.warning("纸上账本记录失败，保留主日报交付（%s）", type(exc).__name__)
    else:
        logger.info("[DRY-RUN] Report rendered (%d chars); file write skipped.", len(markdown))

    rel_path = _relative_report_path(trade_date_tst, mode)
    payload = NotificationPayload(
        relative_report_path=rel_path,
        report_sha256=sha256((markdown if dry_run else saved_path.read_text(encoding="utf-8")).encode("utf-8")).hexdigest(),
        run_meta=run_meta,
        snapshot=snapshot,
        report=outputs.report if outputs else None,
        strategy_output=outputs.strategy_output if outputs else None,
    )
    if skip_notify and not (dry_run or mock):
        payload_path = notification_payload_path or PROJECT_ROOT / "cache" / f"{mode}-{trade_date_tst}-notification.json"
        _write_notification_payload(payload_path, payload)
        logger.info("Saved notification metadata to %s.", payload_path)
        return PublishRecord(
            markdown_path=str(saved_path), notification_payload_path=str(payload_path), skip_reason="等待報告歸檔",
        )

    skip_reason = _report_window_skip_reason(
        mode, now_taipei(), target_date=target_date, force=force, mock=mock, dry_run=dry_run,
        enforce_postmarket_window=False,
    )
    if skip_reason:
        logger.info("%s，跳過推播。", skip_reason)
        return PublishRecord(markdown_path=str(saved_path), dry_run=dry_run, skip_reason=skip_reason)

    notification = await _deliver_notification(
        settings, payload, deadline, dry_run=dry_run or mock,
    )
    return PublishRecord(markdown_path=str(saved_path), dry_run=dry_run, **notification.model_dump())


async def _run_weekly_eval(
    trade_date_str: str | None, force: bool, dry_run: bool, mock: bool, *,
    skip_notify: bool = False, notification_payload_path: Path | None = None,
) -> PublishRecord:
    now = now_taipei()
    preview = dry_run or mock
    try:
        as_of = date.fromisoformat(trade_date_str) if trade_date_str else now.date()
        week_label = paper_week_label(as_of)
        path = weekly_eval_output_path(week_label)
        if path.exists() and not (force or preview):
            return PublishRecord(markdown_path=str(path), skipped_idempotent=True, skip_reason="本週報告已存在")
        if mock:
            ledger, fetch_history = mock_paper_inputs(as_of)
            ledger = evaluate_paper_ledger(ledger, as_of, fetch_history)
        else:
            ledger = load_paper_ledger(PROJECT_ROOT / PAPER_LEDGER_PATH)
            thresholds = load_yaml("thresholds.yaml")
            ledger = evaluate_paper_ledger(
                ledger, as_of, fetch_tw_ohlc_history,
                is_trading_session=lambda day: is_taiwan_trading_day(day, thresholds),
            )
        summary = build_paper_eval_summary(ledger, as_of)
        run_meta = RunMetadata(
            run_id=f"weekly-eval-{week_label}", mode="weekly_eval", trade_date_tst=as_of.isoformat(),
            generated_at_tst=now.strftime("%Y-%m-%d %H:%M"), is_mock=mock,
        )
        markdown = render_weekly_eval_markdown(run_meta, summary)
        if preview:
            logger.info("周报预览 %s，已渲染 %d 字符，含 %d 个有效样本", week_label, len(markdown), summary.sample_count)
            return PublishRecord(markdown_path=str(path), dry_run=True, skip_reason="預覽模式")
        save_paper_week(
            ledger, summary, ledger_path=PROJECT_ROOT / PAPER_LEDGER_PATH,
            summary_path=PROJECT_ROOT / PAPER_SUMMARY_PATH, for_archive=skip_notify,
        )
        path = save_weekly_eval_markdown(markdown, week_label)
        payload = NotificationPayload(
            run_meta=run_meta, snapshot=MarketSnapshot(captured_at_tst=run_meta.generated_at_tst),
            weekly_eval=summary, relative_report_path=paper_report_relative_path(week_label).as_posix(),
            report_sha256=sha256(markdown.encode("utf-8")).hexdigest(),
        )
        if skip_notify:
            metadata = notification_payload_path or PROJECT_ROOT / "cache" / "report-bundle" / "notification.json"
            _write_notification_payload(metadata, payload)
            return PublishRecord(markdown_path=str(path), notification_payload_path=str(metadata), skip_reason="等待週報歸檔")
    except (OSError, ValueError) as exc:
        logger.error("周报生成失败（%s）", type(exc).__name__)
        return PublishRecord(markdown_path="", dry_run=preview, status="failed", errors=["週報日期、路徑或帳本無效"])

    settings = load_settings()
    notification = await _deliver_notification(
        settings, payload, monotonic() + settings.pipeline_total_deadline_seconds, dry_run=False,
    )
    return PublishRecord(markdown_path=str(path), **notification.model_dump())


def _relative_report_path(day: str, mode: DailyMode) -> str:
    return f"reports/{day[:4]}/{day[5:7]}/{day}-{mode}.md"


def _write_notification_payload(path: Path, payload: NotificationPayload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temp_path = Path(stream.name)
        try:
            stream.write(payload.model_dump_json())
        except BaseException:
            stream.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


async def _deliver_notification(
    settings: AppSettings, payload: NotificationPayload, deadline: float,
    *, dry_run: bool, commit_sha: str | None = None,
) -> NotificationResult:
    if monotonic() >= deadline:
        return NotificationResult(skip_reason="管線總時間預算已用完，報告已寫入")
    if payload.run_meta.mode == "weekly_eval":
        publisher = send_weekly_eval_notifications
        fields = {"summary": payload.weekly_eval}
    elif payload.run_meta.mode == "sentinel":
        publisher = send_sentinel_notifications
        fields = {"snapshot": payload.snapshot, "alert": payload.alert}
    else:
        publisher = send_notifications
        fields = {"snapshot": payload.snapshot, "report": payload.report, "strategy_output": payload.strategy_output}
    try:
        result = await _bounded_call(lambda: publisher(
            settings=settings, run_meta=payload.run_meta, **fields,
            relative_report_path=payload.relative_report_path, dry_run=dry_run,
            report_commit_sha=commit_sha,
            report_sha256=payload.report_sha256,
            delivery_dir=PROJECT_ROOT / "cache" / "notification-delivery", deadline=deadline,
        ), deadline)
    except PipelineDeadlineExceeded:
        return NotificationResult(status="failed", errors=["投遞未在總時間預算內完成"])
    if isinstance(result, tuple):
        # Preserve the CLI's legacy publisher integration.
        discord, telegram, errors = result
        status = ("partial" if discord or telegram else "failed") if errors else (
            "sent" if discord or telegram else "skipped"
        )
        return NotificationResult(status=status, discord_sent=discord, telegram_sent=telegram, errors=errors)
    return result


async def _notify_archived(
    payload_path: Path, commit_sha: str, *, dry_run: bool, force: bool,
) -> PublishRecord:
    started = monotonic()
    try:
        payload = NotificationPayload.model_validate_json(payload_path.read_bytes())
        mode = payload.run_meta.mode
        day = date.fromisoformat(payload.run_meta.trade_date_tst).isoformat()
        if payload.run_meta.is_mock:
            raise ValueError
        if mode == "sentinel":
            alert = payload.alert
            if (
                alert is None or alert.trade_date_tst != day or not alert.trigger_push_alert
                or alert.tsi_score < 60 or not SENTINEL_REPORT_PATH.fullmatch(payload.relative_report_path)
            ):
                raise ValueError
            report_path = alert_output_path(alert.detected_at_tst, alert.alert_level, alert.event_slug)
            expected = f"reports/alerts/{report_path.parent.parent.name}/{report_path.parent.name}/{report_path.name}"
            if payload.relative_report_path != expected:
                raise ValueError
        elif mode == "weekly_eval":
            summary = payload.weekly_eval
            as_of = date.fromisoformat(day)
            week_label = paper_week_label(as_of)
            if (
                summary is None or summary.as_of_date != as_of or summary.week_label != week_label
                or payload.relative_report_path != paper_report_relative_path(week_label).as_posix()
            ):
                raise ValueError
            report_path = weekly_eval_output_path(week_label)
        else:
            if payload.relative_report_path != _relative_report_path(day, mode):
                raise ValueError
            report_path = report_output_path(day, mode=mode)
        if sha256(report_path.read_text(encoding="utf-8").encode("utf-8")).hexdigest() != payload.report_sha256:
            raise ValueError
    except (OSError, ValueError):
        return PublishRecord(markdown_path="", dry_run=dry_run, status="failed", errors=[
            "通知中繼資料無效，或與已歸檔的 Markdown 不符",
        ])
    skip_reason = _report_window_skip_reason(
        mode, now_taipei(), target_date=date.fromisoformat(day), force=force, mock=False, dry_run=dry_run,
        enforce_postmarket_window=False,
    )
    if skip_reason:
        return PublishRecord(markdown_path=str(report_path), dry_run=dry_run, skip_reason=skip_reason)
    settings = load_settings()
    notification = await _deliver_notification(
        settings, payload, started + settings.pipeline_total_deadline_seconds, dry_run=dry_run, commit_sha=commit_sha,
    )
    return PublishRecord(markdown_path=str(report_path), dry_run=dry_run, **notification.model_dump())


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Google ADK Taiwan & US Tech Linkage Financial AI Team"
    )
    parser.add_argument(
        "--mode",
        choices=["premarket", "postmarket", "sentinel", "weekly-eval", "dashboard"],
        default="premarket",
        help="Execution pipeline mode",
    )
    parser.add_argument("--budget", type=int, help="Optional positive custom budget in TWD")
    parser.add_argument("--mock-scenario", choices=["calm", "rumor", "l3", "l4"], help="Sentinel mock scenario (default l3)")
    parser.add_argument(
        "--date",
        dest="trade_date",
        default=None,
        help="Override target trade date (YYYY-MM-DD in Asia/Taipei)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate existing reports and override the 08:45 Asia/Taipei premarket cutoff",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pipeline without writing files or sending live webhooks",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use offline mock market data and deterministic synthesizer (no API keys required)",
    )
    parser.add_argument(
        "--ignore-holiday",
        action="store_true",
        help="Run even on Taiwan weekends, holidays, or years without a configured calendar",
    )
    delivery = parser.add_mutually_exclusive_group()
    delivery.add_argument("--skip-notify", action="store_true", help="Write report and notification metadata")
    delivery.add_argument("--notify-only", action="store_true", help="Send using metadata for a previously archived report")
    parser.add_argument("--notification-payload", type=Path, help="Notification metadata JSON path")
    parser.add_argument("--report-commit-sha", help="Archived Git commit (40 hex digits), required by --notify-only")
    args = parser.parse_args(argv)
    if args.mock_scenario is not None and not (args.mode == "sentinel" and args.mock):
        parser.error("--mock-scenario requires --mode sentinel --mock")
    if args.mode in ("sentinel", "weekly-eval", "dashboard") and args.budget is not None:
        parser.error("--budget applies to daily reports")
    if args.budget is not None and args.budget <= 0:
        parser.error("--budget must be a positive integer")
    if args.mode == "dashboard" and (args.notify_only or args.skip_notify or args.notification_payload):
        parser.error("--mode dashboard does not use notification options")
    if args.notify_only:
        if args.notification_payload is None or not re.fullmatch(r"[0-9a-fA-F]{40}", args.report_commit_sha or ""):
            parser.error("--notify-only requires --notification-payload and a full --report-commit-sha")
        if args.mock or args.trade_date or args.budget is not None:
            parser.error("--notify-only uses the date and budget in the archived metadata")
    elif args.report_commit_sha or (
        args.notification_payload is not None and not (args.skip_notify or args.mode == "weekly-eval")
    ):
        parser.error("--report-commit-sha requires --notify-only and --notification-payload requires a delivery mode")
    args.mock_scenario = args.mock_scenario or "l3"
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.mode == "dashboard":
        paths = (PROJECT_ROOT / "reports", PROJECT_ROOT / "state")
        if args.dry_run:
            print(render_dashboard_markdown(*paths), end="")
        else:
            print(write_dashboard_markdown(*paths))
        return 0
    if args.notify_only:
        record = asyncio.run(_notify_archived(
            args.notification_payload, args.report_commit_sha, dry_run=args.dry_run, force=args.force,
        ))
    elif args.mode == "sentinel":
        record = asyncio.run(_run_sentinel(
            trade_date_str=args.trade_date, force=args.force, dry_run=args.dry_run, mock=args.mock,
            mock_scenario=args.mock_scenario, skip_notify=args.skip_notify,
            notification_payload_path=args.notification_payload,
        ))
    elif args.mode == "weekly-eval":
        record = asyncio.run(_run_weekly_eval(
            trade_date_str=args.trade_date, force=args.force, dry_run=args.dry_run, mock=args.mock,
            skip_notify=args.skip_notify or args.notification_payload is not None,
            notification_payload_path=args.notification_payload,
        ))
    else:
        record = asyncio.run(_run_daily(
            mode=args.mode,
            trade_date_str=args.trade_date,
            force=args.force,
            dry_run=args.dry_run,
            mock=args.mock,
            ignore_holiday=args.ignore_holiday,
            budget_twd=args.budget,
            skip_notify=args.skip_notify,
            notification_payload_path=args.notification_payload,
        ))
    logger.info("Pipeline completed (%s): %s", record.status, record.skip_reason or record.markdown_path)
    if record.status in ("partial", "failed"):
        message = "；".join(record.errors)
        if not args.notify_only and not record.markdown_path:
            logger.error("Pipeline failed: %s", message)
            print(f"::error::{message}")
            return 1
        severity = "error" if record.status == "failed" else "warning"
        logger.log(getattr(logging, severity.upper()), "Notification %s: %s", record.status, message)
        if not args.dry_run and os.getenv("GITHUB_ACTIONS", "").lower() == "true":
            print(f"::{severity} title=Notification {record.status}::{message}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
