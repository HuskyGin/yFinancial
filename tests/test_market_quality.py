import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from src import main
from src.collectors import market_data
from src.config_loader import TAIPEI_TZ, load_settings
from src.publishers import markdown_renderer
from src.publishers.webhooks import build_discord_payload, build_telegram_messages
from src.schemas.market import TWMarketSnapshot


TRADE_DATE = "2026-12-07"


def _yahoo_frame(mode, failure):
    if failure == "all":
        return pd.DataFrame()

    us_columns = ["^GSPC", "^IXIC", "^SOX", "TSM", "NVDA"]
    tw_columns = ["^TWII", "2330.TW"]
    closes = {ticker: {"2026-12-03": 100, "2026-12-04": 100} for ticker in us_columns}
    closes["^VIX"] = {"2026-12-03": 15, "2026-12-04": 15}
    tw_sessions = ("2026-12-04", "2026-12-07") if mode == "postmarket" else ("2026-12-03", "2026-12-04")
    closes.update({ticker: dict.fromkeys(tw_sessions, 100) for ticker in tw_columns})
    if failure == "partial":
        del closes["^SOX"]
    elif failure == "stale":
        closes["^SOX"] = {"2026-12-01": 90, "2026-12-02": 100}
    elif failure == "no_previous_close":
        closes["^SOX"] = {"2026-12-04": 100}
    elif failure == "zero_previous_close":
        closes["^SOX"]["2026-12-03"] = 0
    elif failure == "older_previous_close":
        closes["^SOX"] = {"2026-12-02": 90, "2026-12-04": 100}
    frame = pd.DataFrame({(ticker, "Close"): bars for ticker, bars in closes.items()})
    frame.index = pd.to_datetime(frame.index)
    return frame.sort_index()


@pytest.fixture
def offline_providers(monkeypatch):
    settings = replace(load_settings(), gemini_api_key="offline", fred_api_key="")
    monkeypatch.setattr(market_data, "_fetch_stooq_fallback", lambda *args, **kwargs: None)
    monkeypatch.setattr(market_data, "collect_tw_market_snapshot", lambda *args, **kwargs: TWMarketSnapshot())
    return settings


@pytest.mark.parametrize("mode", ["premarket", "postmarket"])
@pytest.mark.parametrize(
    "failure,gap,coverage",
    [
        ("all", "^SOX 缺有效收盤價", "0/8"),
        ("partial", "^SOX 缺有效收盤價", "7/8"),
        ("stale", "^SOX 資料過期（2026-12-02，應為 2026-12-04）", "7/8"),
        ("no_previous_close", "^SOX 缺有效前收（previous close）", "7/8"),
        ("zero_previous_close", "^SOX 缺有效前收（previous close）", "7/8"),
        ("older_previous_close", "^SOX 前收（previous close）日期為 2026-12-02，應為 2026-12-03", "7/8"),
    ],
)
def test_market_gaps_pause_analysis_and_budget_in_all_channels(
    mode, failure, gap, coverage, offline_providers, monkeypatch, tmp_path,
):
    yahoo = _yahoo_frame(mode, failure)
    monkeypatch.setattr(market_data.yf, "download", lambda **kwargs: yahoo)
    monkeypatch.setattr(main, "load_settings", lambda: offline_providers)
    now = (
        datetime(2026, 12, 6, 23, 20, tzinfo=timezone.utc)
        if mode == "premarket"
        else datetime(2026, 12, 7, 8, 25, tzinfo=timezone.utc)
    )
    monkeypatch.setattr(main, "now_taipei", lambda: now)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(market_data, "CACHE_DIR", tmp_path / "cache")

    def broken_rss(settings):
        raise RuntimeError("offline RSS outage")

    monkeypatch.setattr(main, "collect_rss_news", broken_rss)

    def unexpected_analysis(*args, **kwargs):
        pytest.fail("An unassessable snapshot must bypass analysis and budget sizing")

    monkeypatch.setattr(main, "run_adk_premarket_team", unexpected_analysis)
    monkeypatch.setattr(main, "run_adk_daily_team", unexpected_analysis)
    monkeypatch.setattr(main, "run_rule_based_daily_team", unexpected_analysis)
    notification_text = []

    def capture_notification(**kwargs):
        args = [kwargs[key] for key in ("run_meta", "snapshot", "report")]
        snapshot = kwargs["snapshot"]
        assert snapshot.data_status == "UNASSESSABLE"
        assert snapshot.baseline_alert_level is snapshot.baseline_tsi_score is None
        assert snapshot.anomaly_flags == []
        assert kwargs["report"] is None and kwargs["strategy_output"] is None
        assert any("RSS 新聞抓取異常" in item for item in snapshot.data_gaps)
        discord = build_discord_payload(*args, strategy_output=kwargs["strategy_output"])
        telegram = build_telegram_messages(*args, strategy_output=kwargs["strategy_output"])
        assert len(discord["embeds"]) == len(telegram) == 1
        notification_text.extend([json.dumps(discord, ensure_ascii=False), telegram[0]])
        return False, False, []

    monkeypatch.setattr(main, "send_notifications", capture_notification)
    run = main.run_premarket if mode == "premarket" else main.run_postmarket
    record = asyncio.run(run(trade_date_str=TRADE_DATE, budget_twd=80000))
    markdown = Path(record.markdown_path).read_text(encoding="utf-8")
    assert len(notification_text) == 2
    for output in [markdown, *notification_text]:
        assert "資料不足／不可評估" in output
        assert "資料日期" in output and "資料缺口" in output
        assert ("日期缺失" if failure == "all" else "2026-12-04") in output
        assert gap in output and f"關鍵行情覆蓋率 {coverage}" in output
        assert "暫停定額試算" in output
        for forbidden in ("L0", "平靜", "偏多", "偏空", "3 萬", "20 萬", "100 萬", "80,000", "股數"):
            assert forbidden not in output


def test_healthy_core_quotes_accept_zero_move_and_market_holidays(offline_providers, monkeypatch):
    # Thanksgiving closes the US market, but Thursday is a normal Taiwan session.
    frame = _yahoo_frame("premarket", None)
    frame.index = pd.to_datetime(["2026-11-24", "2026-11-25"])
    for ticker in ("^TWII", "2330.TW"):
        frame.loc[pd.Timestamp("2026-11-26"), (ticker, "Close")] = 100
    monkeypatch.setattr(market_data.yf, "download", lambda **kwargs: frame)
    snapshot = market_data.collect_market_snapshot(
        offline_providers, trade_date_tst="2026-11-27", use_cache=False, persist_history=False,
    )
    assert snapshot.data_status == "DEGRADED"  # Only supplementary quotes are missing.
    assert snapshot.us_indices["^SOX"].as_of_date == "2026-11-25"
    assert snapshot.tw_benchmarks["^TWII"].as_of_date == "2026-11-26"
    assert snapshot.us_indices["^SOX"].change_pct == 0
    assert snapshot.baseline_alert_level == "L0"
    assert not any("關鍵行情覆蓋率" in gap for gap in snapshot.data_gaps)


def test_persisting_cached_snapshot_cannot_extend_its_ttl(offline_providers, monkeypatch, tmp_path):
    monkeypatch.setattr(market_data, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(market_data, "update_chips_history", lambda *args, **kwargs: None)
    captured = datetime(2026, 12, 7, 7, 25, tzinfo=TAIPEI_TZ)
    now = captured
    monkeypatch.setattr(market_data, "now_taipei", lambda: now)
    snapshot = market_data.build_mock_snapshot(offline_providers, TRADE_DATE)
    market_data.persist_market_snapshot(offline_providers, snapshot, "premarket", TRADE_DATE)

    now = captured + timedelta(seconds=market_data.CACHE_TTL_SECONDS - 1)
    cached = market_data._load_fresh_cache("premarket", TRADE_DATE)
    assert cached == snapshot
    market_data.persist_market_snapshot(offline_providers, cached, "premarket", TRADE_DATE)
    cached.data_gaps.append("示例：重新評估的資料缺口")
    market_data.persist_market_snapshot(offline_providers, cached, "premarket", TRADE_DATE)

    now += timedelta(seconds=2)
    assert market_data._load_fresh_cache("premarket", TRADE_DATE) is None
    snapshot.captured_at_tst = now.strftime("%Y-%m-%d %H:%M:%S")
    market_data.persist_market_snapshot(offline_providers, snapshot, "premarket", TRADE_DATE)
    assert market_data._load_fresh_cache("premarket", TRADE_DATE) == snapshot


def test_old_cache_with_missing_critical_quotes_is_recollected(offline_providers, monkeypatch):
    cached = market_data.build_mock_snapshot(offline_providers, TRADE_DATE)
    del cached.us_indices["^SOX"]
    monkeypatch.setattr(market_data, "_load_fresh_cache", lambda *args: cached)
    monkeypatch.setattr(market_data, "_save_cache", lambda *args: None)
    monkeypatch.setattr(market_data.yf, "download", lambda **kwargs: _yahoo_frame("premarket", None))
    snapshot = market_data.collect_market_snapshot(offline_providers, trade_date_tst=TRADE_DATE)
    assert snapshot.us_indices["^SOX"].close == 100
    assert snapshot.baseline_alert_level == "L0"
