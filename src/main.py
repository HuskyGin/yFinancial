"""CLI entrypoint for Taiwan premarket and postmarket research."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import logging
import os
import sys
from dataclasses import replace
from datetime import date, datetime, time

from src.agents.daily_team import DailyPipelineOutputs, run_adk_daily_team, run_rule_based_daily_team
from src.calculators.market_metrics import is_taiwan_trading_day
from src.collectors.market_data import build_mock_snapshot, collect_market_snapshot
from src.collectors.news_rss import build_mock_news, collect_rss_news
from src.config_loader import PROJECT_ROOT, TAIPEI_TZ, AppSettings, load_settings, now_taipei
from src.publishers.markdown_renderer import (
    is_degraded_report_file,
    render_postmarket_markdown,
    render_premarket_markdown,
    render_unassessable_markdown,
    report_output_path,
    save_report_markdown,
)
from src.publishers.webhooks import send_notifications
from src.schemas.market import MarketSnapshot, NewsItem, RunMetadata
from src.schemas.reports import PublishRecord
from src.schemas.strategy import DailyMode

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Avoid leaking Discord Webhook URLs / Telegram Bot tokens in httpx INFO logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("financial.main")
PREMARKET_CUTOFF = time(8, 45)


def _premarket_skip_reason(
    mode: DailyMode, now: datetime, *, force: bool, mock: bool, dry_run: bool,
) -> str | None:
    if mode != "premarket" or force or mock or dry_run:
        return None
    local = now.astimezone(TAIPEI_TZ)
    if local.time() >= PREMARKET_CUTOFF:
        return f"已達盤前推播截止 {PREMARKET_CUTOFF:%H:%M}（Asia/Taipei，當下 {local:%Y-%m-%d %H:%M}）"
    return None


async def run_adk_premarket_team(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    news_bundle: list[NewsItem],
    custom_budget_twd: int | None = None,
) -> DailyPipelineOutputs | None:
    """Preserve the CLI's premarket injection point and run the daily team."""
    return await run_adk_daily_team(settings, run_meta, snapshot, news_bundle, custom_budget_twd)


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
) -> PublishRecord:
    if budget_twd is not None and budget_twd <= 0:
        raise ValueError("自訂預算須大於 0 元")
    settings = load_settings()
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
            logger.warning("%s，跳過推播。", reason)
            return PublishRecord(markdown_path="", dry_run=dry_run, skip_reason=reason)
        logger.warning("%s，依 %s 繼續執行。", reason, "--mock" if mock else "--ignore-holiday")
    elif not is_trading and not (ignore_holiday or mock):
        reason = f"{trade_date_tst} 台股休市"
        logger.info("%s，跳過推播。", reason)
        return PublishRecord(markdown_path="", dry_run=dry_run, skipped_idempotent=True, skip_reason=reason)

    skip_reason = _premarket_skip_reason(mode, now, force=force, mock=mock, dry_run=dry_run)
    if skip_reason:
        logger.info("%s，跳過推播。", skip_reason)
        return PublishRecord(markdown_path="", dry_run=dry_run, skip_reason=skip_reason)

    # Idempotency guard: prevent duplicate generation/push on the same trading day.
    # Allow a live run with an API key to automatically upgrade a degraded report.
    existing_report = not dry_run and not force and out_path.exists()
    existing_is_degraded = existing_report and is_degraded_report_file(out_path)
    if existing_report:
        can_upgrade_degraded = (
            existing_is_degraded and not mock and bool(settings.gemini_api_key)
        )
        if not can_upgrade_degraded:
            logger.info(
                "Report already exists at %s (degraded=%s; use --force to regenerate).",
                out_path,
                existing_is_degraded,
            )
            return PublishRecord(
                markdown_path=str(out_path),
                dry_run=dry_run,
                skipped_idempotent=True,
            )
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
        collector_options = inspect.signature(collect_market_snapshot).parameters
        options = {
            key: value for key, value in {
                "trade_date_tst": trade_date_tst, "persist_history": not dry_run, "use_cache": not dry_run,
            }.items() if key in collector_options
        }
        snapshot = collect_market_snapshot(settings, mode=mode, **options)
        try:
            news_bundle = collect_rss_news(settings)
        except Exception as exc:
            logger.warning("RSS news collection failed (%s); continuing with empty list.", type(exc).__name__)
            news_bundle = []
            if snapshot.data_status != "UNASSESSABLE":
                snapshot.data_status = "DEGRADED"
            snapshot.data_gaps.append(f"RSS 新聞抓取異常（已降級為空清單：{type(exc).__name__}）")
        logger.info(
            "Collected snapshot (status=%s, gaps=%d) and %d deduplicated news items.",
            snapshot.data_status,
            len(snapshot.data_gaps),
            len(news_bundle),
        )

        degraded_reason = ""
        if snapshot.data_status == "UNASSESSABLE":
            logger.warning("關鍵行情資料不足／不可評估，跳過行情研判及定額試算。")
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
                result = await team(
                    settings=settings,
                    run_meta=run_meta,
                    snapshot=snapshot,
                    news_bundle=news_bundle,
                    **budget_options,
                )
                if isinstance(result, tuple):
                    # Phase 1 integrations may supply only the original report pair.
                    fallback = run_rule_based_daily_team(settings, run_meta, snapshot, news_bundle, budget_twd)
                    assert fallback is not None
                    outputs = replace(fallback, us_linkage=result[0], report=result[1])
                else:
                    outputs = result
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

    if snapshot.data_status == "UNASSESSABLE":
        markdown = render_unassessable_markdown(run_meta, snapshot)
    elif outputs is None:
        raise RuntimeError("可評估的行情缺少分析結果")
    elif mode == "postmarket":
        markdown = render_postmarket_markdown(
            run_meta, snapshot, outputs.us_linkage, outputs.tw_chips, outputs.supply_chain,
            outputs.report, outputs.strategy_output, news_bundle,
        )
    else:
        markdown = render_premarket_markdown(
            run_meta, snapshot, outputs.us_linkage, outputs.report, news_bundle,
            outputs.tw_chips, outputs.supply_chain, outputs.strategy_output,
        )

    saved_path = out_path
    if not dry_run:
        saved_path = save_report_markdown(markdown, trade_date_tst, mode=mode)
        logger.info("Saved %s Markdown report to %s", mode, saved_path)
    else:
        logger.info("[DRY-RUN] Report rendered (%d chars); file write skipped.", len(markdown))

    skip_reason = _premarket_skip_reason(mode, now_taipei(), force=force, mock=mock, dry_run=dry_run)
    if skip_reason:
        logger.info("%s，跳過推播。", skip_reason)
        return PublishRecord(markdown_path=str(saved_path), dry_run=dry_run, skip_reason=skip_reason)

    try:
        rel_path = saved_path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        year, month, _ = trade_date_tst.split("-")
        rel_path = f"reports/{year}/{month}/{saved_path.name}"
    discord_sent, telegram_sent, errors = send_notifications(
        settings=settings,
        run_meta=run_meta,
        snapshot=snapshot,
        report=outputs.report if outputs else None,
        relative_report_path=rel_path,
        dry_run=dry_run or mock,
        strategy_output=outputs.strategy_output if outputs else None,
    )

    return PublishRecord(
        markdown_path=str(saved_path),
        discord_sent=discord_sent,
        telegram_sent=telegram_sent,
        dry_run=dry_run,
        errors=errors,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Google ADK Taiwan & US Tech Linkage Financial AI Team"
    )
    parser.add_argument(
        "--mode",
        choices=["premarket", "postmarket"],
        default="premarket",
        help="Execution pipeline mode",
    )
    parser.add_argument("--budget", type=int, help="Optional positive custom budget in TWD")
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
    args = parser.parse_args(argv)
    if args.budget is not None and args.budget <= 0:
        parser.error("--budget must be a positive integer")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    record = asyncio.run(
        _run_daily(
            mode=args.mode,
            trade_date_str=args.trade_date,
            force=args.force,
            dry_run=args.dry_run,
            mock=args.mock,
            ignore_holiday=args.ignore_holiday,
            budget_twd=args.budget,
        )
    )
    logger.info("Pipeline completed: %s", record.model_dump_json())
    if record.errors:
        logger.warning("Completed with notification warnings: %s", record.errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
