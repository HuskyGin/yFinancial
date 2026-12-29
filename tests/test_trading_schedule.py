import asyncio
import logging
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from src import main
from src.calculators.market_metrics import is_taiwan_trading_day, previous_taiwan_trading_day
from src.collectors.market_data import build_mock_snapshot
from src.config_loader import load_settings, load_yaml
from src.publishers import markdown_renderer


@pytest.mark.parametrize("day", [
    "2026-02-12", "2026-02-13", "2026-09-28", "2027-01-01",
    "2027-02-02", "2027-02-03", "2027-02-10", "2027-06-09", "2027-12-31",
])
def test_twse_nontrading_days(day):
    assert is_taiwan_trading_day(date.fromisoformat(day), load_yaml("thresholds.yaml")) is False


def test_twse_2027_has_242_trading_days_and_finds_previous_session():
    thresholds = load_yaml("thresholds.yaml")
    start = date(2027, 1, 1).toordinal()
    end = date(2028, 1, 1).toordinal()
    assert sum(is_taiwan_trading_day(date.fromordinal(day), thresholds) for day in range(start, end)) == 242
    assert previous_taiwan_trading_day(date(2027, 2, 11), thresholds) == date(2027, 2, 1)
    assert previous_taiwan_trading_day(date(2027, 1, 4), thresholds) == date(2026, 12, 31)
    assert previous_taiwan_trading_day(date(2028, 1, 3), thresholds) is None


@pytest.fixture
def offline_run(monkeypatch, tmp_path):
    settings = replace(load_settings(), gemini_api_key="")
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main, "collect_rss_news", lambda *args: [])
    collected = []
    notifications = []

    def collect_market_snapshot(settings, mode, trade_date_tst):
        collected.append(trade_date_tst)
        return build_mock_snapshot(settings, trade_date_tst, mode)

    def send_notifications(**kwargs):
        notifications.append(kwargs["dry_run"])
        return not kwargs["dry_run"], not kwargs["dry_run"], []

    monkeypatch.setattr(main, "collect_market_snapshot", collect_market_snapshot)
    monkeypatch.setattr(main, "send_notifications", send_notifications)
    return collected, notifications


@pytest.mark.parametrize("force", [False, True])
def test_unknown_year_stops_delivery_and_reports_error(offline_run, monkeypatch, capsys, force):
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2028, 1, 2, 23, 20, tzinfo=timezone.utc))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert is_taiwan_trading_day(date(2028, 1, 3), load_yaml("thresholds.yaml")) is None
    record = asyncio.run(main.run_premarket("2028-01-03", force=force))
    assert record.status == "failed"
    reason, = record.errors
    assert "缺少 2028 年台股休市日曆" in reason
    args = ["--date", "2028-01-03"]
    if force:
        args.append("--force")
    assert main.main(args) == 1
    assert f"::error::{reason}" in capsys.readouterr().out
    assert not record.discord_sent and not record.telegram_sent
    assert offline_run == ([], [])


def test_known_holiday_remains_a_successful_skip(offline_run, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    record = asyncio.run(main.run_premarket("2027-02-02", force=True))
    assert record.status == "skipped"
    assert record.skip_reason == "2027-02-02 台股休市"
    assert record.errors == []
    assert main.main(["--date", "2027-02-02", "--force"]) == 0
    assert capsys.readouterr().out == ""
    assert offline_run == ([], [])


@pytest.mark.parametrize("mock", [False, True])
def test_unknown_year_can_run_with_explicit_override(offline_run, monkeypatch, mock):
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2028, 1, 2, 23, 20, tzinfo=timezone.utc))
    record = asyncio.run(main.run_premarket("2028-01-03", ignore_holiday=not mock, mock=mock))
    assert record.skip_reason is None
    assert offline_run == (([] if mock else ["2028-01-03"]), [mock])


@pytest.mark.parametrize("minute,force,will_send", [(44, False, True), (45, False, False), (46, False, False), (46, True, True)])
def test_premarket_cutoff_is_inclusive_and_uses_taipei_time(
    offline_run, monkeypatch, caplog, minute, force, will_send,
):
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 7, 0, minute, tzinfo=timezone.utc))
    with caplog.at_level(logging.INFO, logger=main.logger.name):
        record = asyncio.run(main.run_premarket("2026-12-07", force=force))
    assert record.discord_sent is record.telegram_sent is will_send
    if will_send:
        assert record.skip_reason is None
        assert offline_run == (["2026-12-07"], [False])
    else:
        assert "08:45（Asia/Taipei" in record.skip_reason
        assert record.skip_reason in caplog.text
        assert offline_run == ([], [])


def test_premarket_processing_that_crosses_cutoff_archives_without_pushing(offline_run, monkeypatch):
    times = iter(datetime(2026, 12, 7, 0, minute, tzinfo=timezone.utc) for minute in (44, 45))
    monkeypatch.setattr(main, "now_taipei", lambda: next(times))
    record = asyncio.run(main.run_premarket("2026-12-07"))
    assert "08:45（Asia/Taipei" in record.skip_reason
    assert record.markdown_path
    assert not record.discord_sent and not record.telegram_sent
    assert offline_run == (["2026-12-07"], [])


def test_dry_run_after_premarket_cutoff_renders_without_saving_or_sending(offline_run, monkeypatch, caplog):
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 7, 0, 46, tzinfo=timezone.utc))
    with caplog.at_level(logging.INFO, logger=main.logger.name):
        record = asyncio.run(main.run_premarket("2026-12-07", dry_run=True))
    assert record.skip_reason is None
    assert record.dry_run
    assert "[DRY-RUN] Report rendered" in caplog.text
    assert record.markdown_path and not Path(record.markdown_path).exists()
    assert not record.discord_sent and not record.telegram_sent
    assert offline_run == (["2026-12-07"], [True])


def test_mock_bypasses_premarket_cutoff_but_stays_offline(offline_run, monkeypatch):
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 7, 0, 46, tzinfo=timezone.utc))
    record = asyncio.run(main.run_premarket("2026-12-07", mock=True))
    assert record.skip_reason is None
    assert not record.discord_sent and not record.telegram_sent
    assert offline_run == ([], [True])


@pytest.mark.parametrize("hour,minute,force,allowed", [
    (6, 29, False, False),
    (6, 30, False, True),
    (6, 29, True, True),
])
def test_premarket_window_lower_bound(offline_run, monkeypatch, hour, minute, force, allowed):
    # 台北时间为 UTC+8
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 7, hour - 8, minute, tzinfo=timezone.utc)
                        if hour >= 8 else datetime(2026, 12, 6, hour + 16, minute, tzinfo=timezone.utc))
    record = asyncio.run(main.run_premarket("2026-12-07", force=force))
    if allowed:
        assert record.skip_reason is None
        assert offline_run == (["2026-12-07"], [False])
    else:
        assert "06:30（Asia/Taipei" in record.skip_reason
        assert offline_run == ([], [])


@pytest.mark.parametrize("hour,minute,force,allowed,expected_marker", [
    (3, 14, False, False, "15:00（Asia/Taipei"),
    (14, 59, False, False, "15:00（Asia/Taipei"),
    (15, 0, False, True, ""),
    (21, 59, False, True, ""),
    (22, 0, False, False, "22:00（Asia/Taipei"),
    (3, 14, True, True, ""),
])
def test_postmarket_window_guards_same_day_runs(offline_run, monkeypatch, hour, minute, force, allowed, expected_marker):
    utc_day = 7 if hour >= 8 else 6
    utc_hour = hour - 8 if hour >= 8 else hour + 16
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, utc_day, utc_hour, minute, tzinfo=timezone.utc))
    record = asyncio.run(main.run_postmarket("2026-12-07", force=force))
    if allowed:
        assert record.skip_reason is None
        assert offline_run == (["2026-12-07"], [False])
    else:
        assert expected_marker in record.skip_reason
        assert offline_run == ([], [])


def test_future_target_date_is_blocked_and_past_postmarket_backfill_is_allowed(offline_run, monkeypatch):
    # 台北时间 2026-12-07 07:20
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 6, 23, 20, tzinfo=timezone.utc))
    future = asyncio.run(main.run_postmarket("2026-12-08"))
    assert "尚未到達" in future.skip_reason
    assert offline_run == ([], [])

    backfill = asyncio.run(main.run_postmarket("2026-12-04"))
    assert backfill.skip_reason is None
    assert offline_run == (["2026-12-04"], [False])
