"""End-to-end tests for Google ADK wiring, mock premarket pipeline, and webhooks."""

import asyncio
from pathlib import Path

from src.agents.premarket_team import build_premarket_adk_agent, run_mock_premarket_team
from src.collectors.market_data import build_mock_snapshot
from src.collectors.news_rss import build_mock_news
from src.config_loader import load_settings
from src.main import run_premarket
from src.publishers.markdown_renderer import render_premarket_markdown
from src.publishers.webhooks import build_discord_payload, build_telegram_message
from src.schemas.market import RunMetadata
from src.schemas.reports import DailyReportSchema, USLinkageOutput


def test_adk_premarket_sequential_agent_wiring():
    settings = load_settings()
    pipeline = build_premarket_adk_agent(settings)

    assert pipeline.name == "PremarketDailyReportPipeline"
    assert len(pipeline.sub_agents) == 2
    a1, a5 = pipeline.sub_agents
    assert a1.name == "USLinkageAnalyst"
    assert a1.output_key == "us_linkage"
    assert a1.output_schema is USLinkageOutput
    assert a5.name == "ChiefStrategist"
    assert a5.output_key == "draft_report"
    assert a5.output_schema is DailyReportSchema


def test_mock_render_and_webhook_payloads():
    settings = load_settings()
    trade_date = "2026-12-07"
    run_meta = RunMetadata(
        run_id="test-run",
        mode="premarket",
        trade_date_tst=trade_date,
        generated_at_tst=f"{trade_date} 07:25",
        is_mock=True,
    )
    snapshot = build_mock_snapshot(settings, trade_date)
    news = build_mock_news(trade_date)
    us_linkage, report = run_mock_premarket_team(run_meta, snapshot, news)

    md = render_premarket_markdown(run_meta, snapshot, us_linkage, report, news)
    assert f"台股盤前美股連動早報｜{trade_date}" in md
    assert "TSM" in md
    assert "基準情境 (Base)" in md
    assert "免責聲明" in md

    discord = build_discord_payload(run_meta, snapshot, report, "https://github.com/u/r/blob/main/reports/test.md")
    assert len(discord["embeds"]) == 1
    assert len(discord["embeds"][0]["fields"]) == 5

    tg = build_telegram_message(run_meta, snapshot, report, "https://github.com/u/r/blob/main/reports/test.md")
    assert len(tg) <= 3900
    assert "費半 SOX" in tg
    assert "TSM ADR" in tg


def test_e2e_mock_pipeline_and_idempotency(tmp_path: Path, monkeypatch):
    # Redirect reports output directory into tmp_path so tests never pollute repo
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)

    rec1 = asyncio.run(
        run_premarket(trade_date_str="2026-12-07", mock=True, dry_run=False, force=False)
    )
    assert rec1.skipped_idempotent is False
    out_file = Path(rec1.markdown_path)
    assert out_file.exists()
    content = out_file.read_text(encoding="utf-8")
    assert "台股盤前美股連動早報｜2026-12-07" in content

    # Second run without --force must skip idempotently
    rec2 = asyncio.run(
        run_premarket(trade_date_str="2026-12-07", mock=True, dry_run=False, force=False)
    )
    assert rec2.skipped_idempotent is True
