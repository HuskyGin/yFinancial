"""Required daily close coverage for Taiwan premarket and postmarket briefs."""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import date

from src.schemas.market import MarketSnapshot, QuoteSnapshot

# All eight indicators must have a usable close for the expected market session.
CRITICAL_MARKET_TICKERS = {
    "us_indices": ("^GSPC", "^IXIC", "^SOX"),
    "us_tech_bellwethers": ("TSM", "NVDA"),
    "macro_indicators": ("^VIX",),
    "tw_benchmarks": ("^TWII", "2330.TW"),
}


def critical_market_quotes(snapshot: MarketSnapshot) -> Iterator[tuple[str, str, QuoteSnapshot | None]]:
    for group, tickers in CRITICAL_MARKET_TICKERS.items():
        quotes: dict[str, QuoteSnapshot] = getattr(snapshot, group)
        market = "台股" if group == "tw_benchmarks" else "美股"
        for ticker in tickers:
            yield market, ticker, quotes.get(ticker)


def quote_has_daily_change(quote: QuoteSnapshot) -> bool:
    return (
        quote.close is not None and math.isfinite(quote.close) and quote.close > 0
        and quote.prev_close is not None and math.isfinite(quote.prev_close) and quote.prev_close > 0
        and quote.change_pct is not None and math.isfinite(quote.change_pct)
    )


def critical_market_gaps(
    snapshot: MarketSnapshot,
    us_sessions: tuple[date, date],
    tw_sessions: tuple[date | None, date | None],
) -> list[str]:
    sessions = {"美股": us_sessions, "台股": tw_sessions}
    gaps = []
    total = 0
    for market, ticker, quote in critical_market_quotes(snapshot):
        total += 1
        latest, previous = sessions[market]
        expected = latest.isoformat() if latest else None
        if quote is None:
            gaps.append(f"{ticker} 缺報價（資料日期缺失）")
        elif quote.close is None or not math.isfinite(quote.close) or quote.close <= 0:
            gaps.append(f"{ticker} 缺有效收盤價（資料日期 {quote.as_of_date or '缺失'}）")
        elif expected is None:
            gaps.append(f"{ticker} 缺台股休市日曆，無法確認資料日期 {quote.as_of_date or '缺失'}")
        elif not quote.as_of_date:
            gaps.append(f"{ticker} 資料日期缺失（應為 {expected}）")
        elif quote.as_of_date != expected:
            reason = "資料過期" if quote.as_of_date < expected else "資料日期超出預期"
            gaps.append(f"{ticker} {reason}（{quote.as_of_date}，應為 {expected}）")
        elif not quote_has_daily_change(quote):
            gaps.append(f"{ticker} 缺有效前收（previous close）或漲跌幅（{quote.as_of_date}）")
        elif previous and quote.prev_as_of_date and quote.prev_as_of_date != previous.isoformat():
            gaps.append(f"{ticker} 前收（previous close）日期為 {quote.prev_as_of_date}，應為 {previous}")
    if gaps:
        gaps.insert(0, f"關鍵行情覆蓋率 {total - len(gaps)}/{total}（須齊備）")
    return gaps
