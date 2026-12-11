"""Deterministic market metrics, TSM ADR premium, anomaly detection, and TW calendar."""

from __future__ import annotations

from datetime import date
from typing import Any

from src.schemas.market import MarketSnapshot, QuoteSnapshot, TSMADRSnapshot


def calculate_tsm_adr_premium(
    adr_close_usd: float | None,
    usd_twd: float | None,
    tw_2330_close: float | None,
    adr_change_pct: float | None = None,
    adr_ratio: int = 5,
) -> TSMADRSnapshot:
    """Compute TSM ADR TWD-equivalent price and premium/discount vs TW 2330.

    Formula (1 TSM ADR = 5 ordinary shares of 2330.TW):
        adr_twd_equivalent = (adr_close_usd * usd_twd) / 5
        premium_pct = ((adr_twd_equivalent / tw_2330_close) - 1) * 100
    """
    if (
        adr_close_usd is None
        or usd_twd is None
        or tw_2330_close is None
        or adr_close_usd <= 0
        or usd_twd <= 0
        or tw_2330_close <= 0
    ):
        return TSMADRSnapshot(
            adr_close_usd=adr_close_usd,
            adr_change_pct=adr_change_pct,
            usd_twd=usd_twd,
            tw_2330_close=tw_2330_close,
            note="資料不足，無法計算 TSM ADR 溢折價",
        )

    equiv = round((adr_close_usd * usd_twd) / adr_ratio, 2)
    premium_pct = round(((equiv / tw_2330_close) - 1.0) * 100.0, 2)
    direction = "溢價" if premium_pct >= 0 else "折價"
    return TSMADRSnapshot(
        adr_close_usd=round(adr_close_usd, 2),
        adr_change_pct=round(adr_change_pct, 2) if adr_change_pct is not None else None,
        usd_twd=round(usd_twd, 3),
        tw_2330_close=round(tw_2330_close, 2),
        adr_twd_equivalent=equiv,
        premium_pct=premium_pct,
        note=f"折合台幣約 {equiv:.2f} 元（對 2330 收盤 {tw_2330_close:.2f} 元{direction} {abs(premium_pct):.2f}%）",
    )


def _abs_pct(quote: QuoteSnapshot | None) -> float:
    if quote is None or quote.change_pct is None:
        return 0.0
    return abs(quote.change_pct)


def detect_anomaly_flags(
    snapshot: MarketSnapshot,
    thresholds_cfg: dict[str, Any],
) -> tuple[list[str], int, str]:
    """Deterministically detect cross-market anomalies and baseline TSI score."""
    th = thresholds_cfg.get("anomaly_thresholds", {})
    flags: list[str] = []
    score = 12  # Calm baseline

    sox = snapshot.us_indices.get("^SOX")
    if _abs_pct(sox) >= float(th.get("sox_move_pct", 3.0)):
        flags.append(f"SOX_MOVE_GE_{th.get('sox_move_pct', 3.0)}PCT")
        score += 22

    sp500 = snapshot.us_indices.get("^GSPC")
    if _abs_pct(sp500) >= float(th.get("sp500_move_pct", 1.5)):
        flags.append(f"SP500_MOVE_GE_{th.get('sp500_move_pct', 1.5)}PCT")
        score += 15

    vix = snapshot.macro_indicators.get("^VIX")
    if vix is not None:
        if (vix.change_pct or 0.0) >= float(th.get("vix_spike_pct", 15.0)):
            flags.append("VIX_SPIKE_ALERT")
            score += 20
        if (vix.close or 0.0) >= float(th.get("vix_high_level", 25.0)):
            flags.append("VIX_HIGH_REGIME")
            score += 18

    us10y = snapshot.macro_indicators.get("^TNX")
    if us10y is not None and us10y.change is not None:
        # Yahoo ^TNX is already in percentage points (e.g., 4.35 -> change 0.12 = 12 bps)
        bps = abs(us10y.change) * 100.0
        if bps >= float(th.get("us10y_jump_bps", 10.0)):
            flags.append("US10Y_JUMP_GE_10BP")
            score += 14

    usdjpy = snapshot.macro_indicators.get("JPY=X")
    if _abs_pct(usdjpy) >= float(th.get("usdjpy_move_pct", 1.5)):
        flags.append("USDJPY_CARRY_WATCH")
        score += 15

    tsm = snapshot.us_tech_bellwethers.get("TSM")
    if _abs_pct(tsm) >= float(th.get("tsm_adr_move_pct", 3.5)):
        flags.append("TSM_ADR_BIG_MOVE")
        score += 12

    foreign_oi = snapshot.tw_market.futures.foreign_tx_net_oi
    if foreign_oi is not None and foreign_oi <= -40_000:
        flags.append("FOREIGN_FUTURES_NET_SHORT_WARN")
        score += 12

    institutional_total = snapshot.tw_market.institutional.total_net_bn
    if institutional_total is not None and institutional_total <= -30.0:
        flags.append("TW_INSTITUTIONAL_HEAVY_SELL")
        score += 10

    score = min(100, score)
    if score >= 80:
        level = "L4"
    elif score >= 60:
        level = "L3"
    elif score >= 40:
        level = "L2"
    elif score >= 20:
        level = "L1"
    else:
        level = "L0"

    return flags, score, level


def is_taiwan_trading_day(target_date: date, thresholds_cfg: dict[str, Any]) -> bool:
    """Return True if target_date is a regular Taiwan stock trading weekday."""
    if target_date.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    holidays = set(thresholds_cfg.get("taiwan_holidays_2026", []))
    return target_date.isoformat() not in holidays
