"""Unit tests for deterministic market calculators and Taiwan trading calendar."""

from datetime import date

from src.calculators.market_metrics import (
    calculate_tsm_adr_premium,
    detect_anomaly_flags,
    is_taiwan_trading_day,
)
from src.config_loader import load_yaml
from src.schemas.market import MarketSnapshot, QuoteSnapshot


def test_tsm_adr_premium_calculation():
    # 196.40 * 32.45 / 5 = 1274.636 -> 1274.64; (1274.64 / 1075 - 1) * 100 = +18.57%
    res = calculate_tsm_adr_premium(
        adr_close_usd=196.40,
        usd_twd=32.45,
        tw_2330_close=1075.00,
        adr_change_pct=2.24,
    )
    assert res.adr_twd_equivalent == 1274.64
    assert res.premium_pct == 18.57
    assert "溢價 18.57%" in res.note


def test_tsm_adr_handles_missing_values():
    res = calculate_tsm_adr_premium(adr_close_usd=None, usd_twd=32.5, tw_2330_close=1000.0)
    assert res.adr_twd_equivalent is None
    assert res.premium_pct is None
    assert "無法計算" in res.note


def test_anomaly_detection_triggers_high_tsi():
    thresholds = load_yaml("thresholds.yaml")
    snap = MarketSnapshot(
        captured_at_tst="2026-12-07 07:20",
        us_indices={
            "^SOX": QuoteSnapshot(ticker="^SOX", name="SOX", close=4800.0, change_pct=-4.2),
            "^GSPC": QuoteSnapshot(ticker="^GSPC", name="SP500", close=5800.0, change_pct=-2.1),
        },
        macro_indicators={
            "^VIX": QuoteSnapshot(ticker="^VIX", name="VIX", close=27.5, change_pct=22.0),
            "^TNX": QuoteSnapshot(ticker="^TNX", name="US10Y", close=4.60, change=0.14),
        },
    )
    flags, score, level = detect_anomaly_flags(snap, thresholds)
    assert any("SOX_MOVE" in f for f in flags)
    assert "VIX_SPIKE_ALERT" in flags
    assert "VIX_HIGH_REGIME" in flags
    assert "US10Y_JUMP_GE_10BP" in flags
    assert score >= 80
    assert level == "L4"


def test_taiwan_trading_day_calendar():
    thresholds = load_yaml("thresholds.yaml")
    # 2026-01-01 is holiday
    assert is_taiwan_trading_day(date(2026, 1, 1), thresholds) is False
    # 2026-12-06 is Sunday
    assert is_taiwan_trading_day(date(2026, 12, 6), thresholds) is False
    # 2026-12-07 is Monday (regular trading day)
    assert is_taiwan_trading_day(date(2026, 12, 7), thresholds) is True
