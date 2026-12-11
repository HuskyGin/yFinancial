"""CLI entrypoint for the Google ADK Financial AI Team (Phase 1 MVP)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import date

from src.agents.premarket_team import run_adk_premarket_team, run_mock_premarket_team
from src.calculators.market_metrics import is_taiwan_trading_day
from src.collectors.market_data import build_mock_snapshot, collect_market_snapshot
from src.collectors.news_rss import build_mock_news, collect_rss_news
from src.config_loader import PROJECT_ROOT, load_settings, now_taipei
from src.publishers.markdown_renderer import (
    is_degraded_report_file,
    render_premarket_markdown,
    report_output_path,
    save_report_markdown,
)
from src.publishers.webhooks import send_notifications
from src.schemas.market import RunMetadata
from src.schemas.reports import PublishRecord

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Avoid leaking Discord Webhook URLs / Telegram Bot tokens in httpx INFO logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("financial.main")


async def run_premarket(
    trade_date_str: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    mock: bool = False,
    ignore_holiday: bool = False,
) -> PublishRecord:
    """Execute Phase 1 Premarket Pipeline end-to-end."""
    settings = load_settings()
    now = now_taipei()
    target_date = (
        date.fromisoformat(trade_date_str) if trade_date_str else now.date()
    )
    trade_date_tst = target_date.isoformat()
    out_path = report_output_path(trade_date_tst, mode="premarket")

    # Idempotency guard: prevent duplicate generation/push on the same trading day.
    # Allow a live run with an API key to automatically upgrade a degraded report.
    existing_is_degraded = out_path.exists() and is_degraded_report_file(out_path)
    if out_path.exists() and not force and not dry_run:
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

    is_trading = is_taiwan_trading_day(target_date, settings.thresholds)
    if not is_trading and not ignore_holiday and not mock:
        logger.info(
            "%s is not a Taiwan trading day (weekend/holiday). Exiting gracefully.",
            trade_date_tst,
        )
        return PublishRecord(
            markdown_path="",
            dry_run=dry_run,
            skipped_idempotent=True,
        )

    run_meta = RunMetadata(
        run_id=f"premarket-{trade_date_tst}-{now.strftime('%H%M%S')}",
        mode="premarket",
        trade_date_tst=trade_date_tst,
        generated_at_tst=now.strftime("%Y-%m-%d %H:%M"),
        is_tw_holiday=not is_trading,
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

    if mock:
        logger.info("Running in --mock mode (offline deterministic data & synthesizer).")
        snapshot = build_mock_snapshot(settings, trade_date_tst)
        news_bundle = build_mock_news(trade_date_tst)
        us_linkage, report = run_mock_premarket_team(run_meta, snapshot, news_bundle)
    else:
        logger.info("Collecting zero-cost market snapshot and RSS news...")
        # Never fabricate prices on live runs: let unrecoverable market snapshot errors fail fast.
        snapshot = collect_market_snapshot(settings, mode="premarket")
        try:
            news_bundle = collect_rss_news(settings)
        except Exception as exc:
            logger.exception("RSS news collection failed; continuing with empty news list.")
            news_bundle = []
            snapshot.data_status = "DEGRADED"
            snapshot.data_gaps.append(f"RSS 新聞抓取異常（已降級為空清單：{type(exc).__name__}）")
        logger.info(
            "Collected snapshot (status=%s, gaps=%d) and %d deduplicated news items.",
            snapshot.data_status,
            len(snapshot.data_gaps),
            len(news_bundle),
        )

        degraded_reason = ""
        if not settings.gemini_api_key:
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
                us_linkage, report = await run_adk_premarket_team(
                    settings=settings,
                    run_meta=run_meta,
                    snapshot=snapshot,
                    news_bundle=news_bundle,
                )
            except Exception as exc:
                degraded_reason = (
                    f"Gemini ADK 呼叫失敗（{type(exc).__name__}），改以真實數據搭配規則引擎產出降級簡報"
                )
                logger.exception(
                    "ADK pipeline failed (check GEMINI_API_KEY / VERTEX_API_KEY, "
                    "billing/quota, or model availability). Falling back to "
                    "LLM-degraded deterministic brief with real collected data."
                )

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
            us_linkage, report = run_mock_premarket_team(
                run_meta, snapshot, news_bundle
            )

    markdown = render_premarket_markdown(
        run_meta=run_meta,
        snapshot=snapshot,
        us_linkage=us_linkage,
        report=report,
        news_bundle=news_bundle,
    )

    saved_path = out_path
    if not dry_run:
        saved_path = save_report_markdown(markdown, trade_date_tst, mode="premarket")
        logger.info("Saved premarket Markdown report to %s", saved_path)
    else:
        logger.info("[DRY-RUN] Report rendered (%d chars); file write skipped.", len(markdown))

    rel_path = str(saved_path.relative_to(PROJECT_ROOT))
    discord_sent, telegram_sent, errors = send_notifications(
        settings=settings,
        run_meta=run_meta,
        snapshot=snapshot,
        report=report,
        relative_report_path=rel_path,
        dry_run=dry_run,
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
        choices=["premarket"],
        default="premarket",
        help="Execution pipeline mode (Phase 1 supports: premarket)",
    )
    parser.add_argument(
        "--date",
        dest="trade_date",
        default=None,
        help="Override target trade date (YYYY-MM-DD in Asia/Taipei)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate report even if today's report already exists",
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
        help="Run even on Taiwan weekends or holidays",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    record = asyncio.run(
        run_premarket(
            trade_date_str=args.trade_date,
            force=args.force,
            dry_run=args.dry_run,
            mock=args.mock,
            ignore_holiday=args.ignore_holiday,
        )
    )
    logger.info("Pipeline completed: %s", record.model_dump_json())
    if record.errors:
        logger.warning("Completed with notification warnings: %s", record.errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
