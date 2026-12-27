"""Zero-cost market snapshot collector (yfinance + optional FRED + Stooq fallback + cache)."""

from __future__ import annotations

import csv
import json
import logging
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from typing import Any

import httpx
import yfinance as yf

from src.calculators.market_metrics import (
    calculate_tsm_adr_premium,
    detect_anomaly_flags,
    is_taiwan_trading_day,
    previous_taiwan_trading_day,
    previous_us_equity_trading_day,
)
from src.calculators.market_quality import CRITICAL_MARKET_TICKERS, critical_market_gaps, quote_has_daily_change
from src.collectors.tw_market_data import build_mock_tw_market_snapshot, collect_tw_market_snapshot, update_chips_history
from src.config_loader import CACHE_DIR, TAIPEI_TZ, AppSettings, get_http_trust_env, now_taipei
from src.schemas.market import MarketSnapshot, QuoteSnapshot

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 900  # 15 minutes
_YAHOO_LOCK = Lock()
_YAHOO_CACHE: TemporaryDirectory | None = None
_STOOQ_MAP = {
    "^GSPC": "^spx", "^IXIC": "^ndq", "^DJI": "^dji", "^SOX": "^sox",
    "TSM": "tsm.us", "NVDA": "nvda.us", "AAPL": "aapl.us",
    "MSFT": "msft.us", "AMD": "amd.us", "AVGO": "avgo.us",
}


def _download_yahoo(tickers: list[str], *, timeout: float, **window: str) -> Any:
    global _YAHOO_CACHE
    # 时区与 Cookie 缓存使用进程独立目录，并串行使用 yfinance 的共享下载状态。
    with _YAHOO_LOCK:
        if _YAHOO_CACHE is None:
            cache = TemporaryDirectory(prefix="yfinancial-yahoo-", ignore_cleanup_errors=True)
            yf.set_tz_cache_location(cache.name)
            _YAHOO_CACHE = cache
        return yf.download(
            tickers=tickers, **window, interval="1d", group_by="ticker", auto_adjust=False,
            progress=False, threads=False, timeout=timeout,
        )


def _collect_yahoo_bars(
    tickers: list[str], parse, *, timeout: float,
    skip_single_retry: frozenset[str] = frozenset(), **window: str,
) -> dict[str, Any]:
    def collect(batch: list[str]) -> dict[str, Any]:
        try:
            frame = _download_yahoo(batch, timeout=timeout, **window)
        except Exception as exc:
            logger.warning("Yahoo 行情下载失败（%s）", type(exc).__name__)
            return {}
        if frame is None or frame.empty:
            return {}
        results = {}
        for ticker in batch:
            try:
                if frame.columns.nlevels > 1:
                    bars = frame[ticker.upper()]
                elif len(batch) == 1:
                    bars = frame
                else:
                    continue
                value = parse(ticker, bars)
                if value:
                    results[ticker] = value
            except (KeyError, ValueError, TypeError, AttributeError):
                logger.debug("Yahoo 缺少 %s 的有效日线", ticker)
        return results

    tickers = list(dict.fromkeys(tickers))
    if not tickers:
        return {}
    data = collect(tickers)
    if len(tickers) > 1:
        for ticker in tickers:
            if ticker not in data and ticker not in skip_single_retry:
                data.update(collect([ticker]))
    return data


def fetch_tw_ohlc_history(
    tickers: list[str], start_date: str, end_date: str,
) -> dict[str, list[dict[str, Any]]]:
    """获取含起止日的台股未调整 OHLC，按日期升序返回。"""
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if start > end:
        return {}

    def parse(_ticker: str, frame: Any) -> list[dict[str, Any]]:
        rows = {}
        for stamp, row in frame[["Open", "High", "Low", "Close"]].dropna().iterrows():
            day = stamp.date()
            opening, high, low, close = (float(row[key]) for key in ("Open", "High", "Low", "Close"))
            if start <= day <= end and all(math.isfinite(v) and v > 0 for v in (opening, high, low, close)):
                if low <= min(opening, close) and max(opening, close) <= high:
                    rows[day] = {"date": day.isoformat(), "open": opening, "high": high, "low": low, "close": close}
        return [rows[day] for day in sorted(rows)]

    return _collect_yahoo_bars(
        tickers, parse, start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(), timeout=8,
    )


def _cache_path(mode: str) -> Path:
    return CACHE_DIR / f"market_snapshot_{mode}.json"


def _load_fresh_cache(mode: str, trade_date_tst: str) -> MarketSnapshot | None:
    path = _cache_path(mode)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("trade_date_tst") != trade_date_tst:
            return None
        snapshot = MarketSnapshot.model_validate(raw["snapshot"])
        captured_at = datetime.fromisoformat(snapshot.captured_at_tst).replace(tzinfo=TAIPEI_TZ)
    except Exception:
        return None
    age = (now_taipei() - captured_at).total_seconds()
    return snapshot if 0 <= age <= CACHE_TTL_SECONDS else None


def _save_cache(mode: str, trade_date_tst: str, snapshot: MarketSnapshot) -> None:
    path = _cache_path(mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        dir=path.parent, suffix=".tmp", delete=False, mode="w", encoding="utf-8",
    ) as handle:
        temp_path = Path(handle.name)
        try:
            json.dump(
                {"trade_date_tst": trade_date_tst, "snapshot": snapshot.model_dump(mode="json")},
                handle, ensure_ascii=False,
            )
        except Exception:
            handle.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _fetch_fred_latest(series_id: str, api_key: str) -> QuoteSnapshot | None:
    """Fetch latest two observations from free FRED API for macro rates."""
    if not api_key:
        return None
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "sort_order": "desc",
        "limit": 5,
    }
    try:
        with httpx.Client(timeout=10.0, trust_env=get_http_trust_env()) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            obs = [
                o
                for o in resp.json().get("observations", [])
                if o.get("value") not in (None, ".", "")
            ]
        if len(obs) < 2:
            return None
        latest = float(obs[0]["value"])
        prev = float(obs[1]["value"])
        change = round(latest - prev, 4)
        change_pct = round(((latest / prev) - 1.0) * 100.0, 2) if prev else None
        return QuoteSnapshot(
            ticker=f"FRED:{series_id}",
            name=f"FRED {series_id}",
            close=round(latest, 4),
            prev_close=round(prev, 4),
            change=change,
            change_pct=change_pct,
            as_of_date=obs[0]["date"],
            source="fred",
            unit="pct",
        )
    except Exception as exc:
        logger.warning("FRED fetch failed for %s: %s", series_id, type(exc).__name__)
        return None


def _fetch_stooq_fallback(
    ticker: str, name: str, unit: str = "price", *, cutoff: str | None = None,
) -> QuoteSnapshot | None:
    """Lightweight zero-cost Stooq CSV fallback for major US tickers."""
    symbol = _STOOQ_MAP.get(ticker)
    if not symbol:
        return None
    url = f"https://stooq.com/q/d/l/?s={symbol}&i=d"
    try:
        with httpx.Client(timeout=10.0, trust_env=get_http_trust_env()) as client:
            resp = client.get(url)
            resp.raise_for_status()
        closes = {}
        for row in csv.DictReader(resp.text.splitlines()):
            day = row.get("Date") or ""
            if cutoff and day > cutoff:
                continue
            try:
                day = date.fromisoformat(day).isoformat()
                value = float(row.get("Close") or "")
            except ValueError:
                continue
            if math.isfinite(value) and value > 0:
                closes[day] = value
        if len(closes) < 2:
            return None
        prev_day, last_day = sorted(closes)[-2:]
        prev_close, close = closes[prev_day], closes[last_day]
        change = round(close - prev_close, 4)
        change_pct = round(((close / prev_close) - 1.0) * 100.0, 2) if prev_close else None
        return QuoteSnapshot(
            ticker=ticker,
            name=name,
            close=round(close, 4),
            prev_close=round(prev_close, 4),
            prev_as_of_date=prev_day,
            change=change,
            change_pct=change_pct,
            as_of_date=last_day,
            source="stooq",
            unit=unit,
        )
    except Exception as exc:
        logger.warning("Stooq 补抓 %s 失败（%s）", ticker, type(exc).__name__)
        return None


def _fetch_yfinance_batch(
    tickers: list[str],
    end_date: str | None = None,
    ticker_cutoffs: dict[str, str] | None = None,
    *,
    parallel: bool = False,
    skip_single_retry: frozenset[str] = frozenset(),
) -> dict[str, dict[str, Any]]:
    """Fetch recent Yahoo bars in a batch and apply each market's date cutoff."""
    window = {"period": "7d"}
    if end_date:
        end = date.fromisoformat(end_date)
        window = {"start": (end - timedelta(days=14)).isoformat(), "end": (end + timedelta(days=1)).isoformat()}

    def parse(ticker: str, frame: Any) -> dict[str, Any] | None:
        closes = frame["Close"].dropna().sort_index()
        cutoff = (ticker_cutoffs or {}).get(ticker, end_date)
        if cutoff:
            closes = closes[[stamp.date().isoformat() <= cutoff for stamp in closes.index]]
        if closes.empty:
            return None
        last_close = float(closes.iloc[-1])
        prev_close = float(closes.iloc[-2]) if len(closes) >= 2 else None
        if not math.isfinite(last_close):
            return None
        if prev_close is not None and not math.isfinite(prev_close):
            prev_close = None
        return {
            "close": round(last_close, 4),
            "prev_close": round(prev_close, 4) if prev_close is not None else None,
            "prev_as_of_date": str(closes.index[-2].date()) if prev_close is not None else None,
            "change": round(last_close - prev_close, 4) if prev_close is not None else None,
            "change_pct": round(((last_close / prev_close) - 1.0) * 100.0, 2) if prev_close else None,
            "as_of_date": str(closes.index[-1].date()),
        }

    # 哨兵采集使用较短的单次请求超时。
    return _collect_yahoo_bars(
        tickers, parse, timeout=3 if parallel else 8, skip_single_retry=skip_single_retry, **window,
    )


def _complete_us_quote(quote: QuoteSnapshot | None, latest: str, previous: str) -> bool:
    return (
        quote is not None and quote.as_of_date == latest
        and quote.prev_as_of_date == previous and quote_has_daily_change(quote)
    )



_SENTINEL_TICKERS = {
    "us_indices": ("^GSPC", "^IXIC", "^SOX"),
    "macro_indicators": ("^VIX", "^TNX", "DX-Y.NYB", "TWD=X", "JPY=X", "NQ=F", "CL=F"),
    "us_tech_bellwethers": ("TSM", "NVDA"),
    "tw_benchmarks": ("^TWII", "2330.TW"),
}


def _sentinel_snapshot(
    settings: AppSettings, captured_at: datetime, bars: dict[str, dict[str, Any]],
) -> MarketSnapshot:
    snapshot = MarketSnapshot(captured_at_tst=captured_at.strftime("%Y-%m-%d %H:%M"), data_status="HEALTHY")
    for group, tickers in _SENTINEL_TICKERS.items():
        labels = {item["ticker"]: item for item in settings.watchlist.get(group, [])}
        bucket = getattr(snapshot, group)
        for ticker in tickers:
            bar = bars.get(ticker)
            if not bar:
                snapshot.data_gaps.append(f"{ticker} 行情缺失")
                continue
            info = labels.get(ticker, {})
            bucket[ticker] = QuoteSnapshot(
                ticker=ticker, name=info.get("name", ticker), unit=info.get("unit", "price"), **bar,
            )
            if bar.get("change_pct") is None:
                snapshot.data_gaps.append(f"{ticker} 缺少前收盤價")
    if not bars:
        snapshot.data_status = "UNASSESSABLE"
    elif snapshot.data_gaps:
        snapshot.data_status = "DEGRADED"
    return snapshot


def collect_sentinel_snapshot(settings: AppSettings, trade_date_tst: str | None = None) -> MarketSnapshot:
    """批量抓取核心行情，不依赖台股盘后筹码和交易日完整性。"""
    captured_at = now_taipei()
    day = date.fromisoformat(trade_date_tst) if trade_date_tst else captured_at.date()
    tickers = [ticker for group in _SENTINEL_TICKERS.values() for ticker in group]
    historical_end = day.isoformat() if day != captured_at.date() else None
    data = _fetch_yfinance_batch(tickers, end_date=historical_end, parallel=True)
    return _sentinel_snapshot(settings, captured_at, data)


def build_mock_sentinel_snapshot(
    settings: AppSettings, trade_date_tst: str, scenario: str = "l3",
) -> MarketSnapshot:
    """构造包含真实计分边界的离线快照。"""
    moves = {
        "calm": {},
        "rumor": {},
        "l3": {"^SOX": -3.2, "^GSPC": -1.7, "TSM": -2.1},
        "l4": {"^SOX": -6.0, "^GSPC": -3.4, "TSM": -7.1, "^VIX": 24, "NQ=F": -4.0},
    }[scenario]
    captured = datetime.fromisoformat(trade_date_tst).replace(hour=21, minute=15, tzinfo=TAIPEI_TZ)
    closes = {"^VIX": 26.0 if scenario == "l4" else 16.0, "^TNX": 4.15, "JPY=X": 150, "TWD=X": 31.8}
    bars = {}
    for tickers in _SENTINEL_TICKERS.values():
        for ticker in tickers:
            previous = closes.get(ticker, 100.0)
            percent = moves.get(ticker, 0.0)
            change = round(previous * percent / 100, 4)
            bars[ticker] = dict(
                close=round(previous + change, 4), prev_close=previous, change=change, change_pct=percent,
                as_of_date=trade_date_tst, source="mock",
            )
    return _sentinel_snapshot(settings, captured, bars)


def _assess_market_snapshot(
    snapshot: MarketSnapshot,
    thresholds: dict[str, Any],
    us_sessions: tuple[date, date],
    tw_sessions: tuple[date | None, date | None],
) -> None:
    critical_gaps = critical_market_gaps(snapshot, us_sessions, tw_sessions)
    snapshot.data_gaps = list(dict.fromkeys([*critical_gaps, *snapshot.data_gaps]))
    if critical_gaps:
        snapshot.data_status = "UNASSESSABLE"
        snapshot.anomaly_flags = []
        snapshot.baseline_tsi_score = None
        snapshot.baseline_alert_level = None
        return
    snapshot.data_status = "DEGRADED" if snapshot.data_gaps else "HEALTHY"
    flags, score, level = detect_anomaly_flags(snapshot, thresholds)
    snapshot.anomaly_flags = flags
    snapshot.baseline_tsi_score = score
    snapshot.baseline_alert_level = level  # type: ignore[assignment]


def collect_market_snapshot(
    settings: AppSettings,
    mode: str = "premarket",
    use_cache: bool = True,
    include_tw_market: bool = True,
    trade_date_tst: str | None = None,
    persist_history: bool = True,
    defer_persistence: bool = False,
) -> MarketSnapshot:
    """Collect US indices, macro rates/FX, US tech bellwethers, and TW benchmarks."""
    today = now_taipei().date()
    target = date.fromisoformat(trade_date_tst) if trade_date_tst else today
    trade_date_tst = target.isoformat()
    previous_day = target - timedelta(days=1)
    us_date = previous_us_equity_trading_day(target, settings.thresholds)
    if mode == "premarket":
        tw_expected = previous_taiwan_trading_day(target, settings.thresholds)
        tw_date = tw_expected or previous_day
    else:
        tw_expected = target if is_taiwan_trading_day(target, settings.thresholds) is not None else None
        tw_date = target
    us_sessions = (us_date, previous_us_equity_trading_day(us_date, settings.thresholds))
    tw_sessions = (tw_expected, previous_taiwan_trading_day(tw_expected, settings.thresholds) if tw_expected else None)
    if use_cache and include_tw_market and persist_history:
        cached = _load_fresh_cache(mode, trade_date_tst)
        if cached is not None and cached.data_status != "UNASSESSABLE":
            _assess_market_snapshot(cached, settings.thresholds, us_sessions, tw_sessions)
            if cached.data_status != "UNASSESSABLE":
                logger.info("Using fresh cached market snapshot (<15 min).")
                return cached

    wl = settings.watchlist
    groups = [
        ("us_indices", wl.get("us_indices", [])),
        ("macro_indicators", wl.get("macro_indicators", [])),
        ("us_tech_bellwethers", wl.get("us_tech_bellwethers", [])),
        ("tw_benchmarks", wl.get("tw_benchmarks", [])),
    ]
    all_tickers = [item["ticker"] for _, items in groups for item in items]
    cutoffs = {item["ticker"]: us_date.isoformat() for group, items in groups[:3]
               if group != "macro_indicators" for item in items}
    cutoffs["^VIX"] = us_date.isoformat()
    cutoffs.update({item["ticker"]: tw_date.isoformat() for item in wl.get("tw_benchmarks", [])})
    critical_us = frozenset(ticker for group, _ in groups[:3] for ticker in CRITICAL_MARKET_TICKERS[group])
    yf_data = _fetch_yfinance_batch(
        all_tickers, end_date=trade_date_tst, ticker_cutoffs=cutoffs, skip_single_retry=critical_us,
    )
    us_latest, us_previous = (day.isoformat() for day in us_sessions)

    snapshot = MarketSnapshot(captured_at_tst=now_taipei().strftime("%Y-%m-%d %H:%M:%S"))
    gaps: list[str] = []

    for group_key, items in groups:
        bucket: dict[str, QuoteSnapshot] = getattr(snapshot, group_key)
        for item in items:
            ticker = item["ticker"]
            name = item.get("name", ticker)
            unit = item.get("unit", "price")
            tw_linked = item.get("tw_linked_group")

            quote_fields = dict(ticker=ticker, name=name, unit=unit, tw_linked_group=tw_linked)
            raw = yf_data.get(ticker)
            quote = QuoteSnapshot(**quote_fields, **raw, source="yfinance") if raw is not None else None
            if ticker in critical_us and not _complete_us_quote(quote, us_latest, us_previous):
                # 单标下载以美股预期交易日为窗口终点，避免批量日线对齐缺行。
                retry = _fetch_yfinance_batch([ticker], end_date=us_latest).get(ticker)
                yahoo_q = QuoteSnapshot(**quote_fields, **retry, source="yfinance") if retry is not None else None
                if _complete_us_quote(yahoo_q, us_latest, us_previous):
                    quote = yahoo_q
                elif ticker in _STOOQ_MAP:
                    stooq_q = _fetch_stooq_fallback(ticker, name, unit=unit, cutoff=us_latest)
                    if stooq_q is not None and _complete_us_quote(stooq_q, us_latest, us_previous):
                        stooq_q.tw_linked_group = tw_linked
                        quote = stooq_q
            if quote is not None:
                bucket[ticker] = quote
                continue

            # Fallback 1: FRED for macro rates
            fred_series = item.get("fred_series")
            if fred_series and settings.fred_api_key:
                fred_q = _fetch_fred_latest(fred_series, settings.fred_api_key)
                if fred_q is not None and fred_q.as_of_date and fred_q.as_of_date <= trade_date_tst:
                    fred_q.ticker = ticker
                    fred_q.name = name
                    bucket[ticker] = fred_q
                    continue

            # Fallback 2: Stooq CSV for major US tickers
            stooq_q = (
                _fetch_stooq_fallback(ticker, name, unit=unit, cutoff=cutoffs.get(ticker, trade_date_tst))
                if ticker not in critical_us else None
            )
            if stooq_q is not None and stooq_q.as_of_date and stooq_q.as_of_date <= cutoffs.get(ticker, trade_date_tst):
                stooq_q.tw_linked_group = tw_linked
                bucket[ticker] = stooq_q
                continue

            # Graceful degradation: record explicit gap, never invent numbers
            if ticker not in CRITICAL_MARKET_TICKERS[group_key]:
                gaps.append(f"{name} ({ticker}) 暫無最新報價")
            bucket[ticker] = QuoteSnapshot(
                ticker=ticker,
                name=name,
                source="unavailable",
                unit=unit,
                tw_linked_group=tw_linked,
                flag="DATA_MISSING",
            )

    if include_tw_market:
        snapshot.tw_market = collect_tw_market_snapshot(
            settings, tw_date.isoformat(), persist_history=persist_history and not defer_persistence,
            night_trade_date_tst=trade_date_tst if mode == "premarket" else None,
        )
        tw = snapshot.tw_market
        for ticker, official in (("^TWII", tw.taiex_index), ("2330.TW", tw.ai_supply_chain.get("2330.TW"))):
            benchmark = snapshot.tw_benchmarks.get(ticker)
            if official and official.close is not None and (
                benchmark is None or benchmark.close is None
                or (official.as_of_date or "", quote_has_daily_change(official))
                >= (benchmark.as_of_date or "", quote_has_daily_change(benchmark))
            ):
                snapshot.tw_benchmarks[ticker] = official
        tw2330 = snapshot.tw_benchmarks.get("2330.TW")
        supply2330 = tw.ai_supply_chain.get("2330.TW")
        if tw2330 and tw2330.close is not None and (
            supply2330 is None or supply2330.close is None
            or (tw2330.as_of_date or "") > (supply2330.as_of_date or "")
        ):
            tw.ai_supply_chain["2330.TW"] = tw2330
            tw.data_gaps = [gap for gap in tw.data_gaps if not gap.startswith("2330.TW ")]
            if tw2330.as_of_date != tw_date.isoformat():
                tw.data_gaps.append(f"2330.TW 最新收盤 {tw2330.as_of_date}，當日報價未更新")
        gaps.extend(tw.data_gaps)

    # Compute deterministic TSM ADR TWD equivalent and premium/discount.
    tsm_q = snapshot.us_tech_bellwethers.get("TSM")
    fx_q = snapshot.macro_indicators.get("TWD=X")
    tw2330_q = snapshot.tw_benchmarks.get("2330.TW")
    snapshot.tsm_adr = calculate_tsm_adr_premium(
        adr_close_usd=tsm_q.close if tsm_q else None,
        usd_twd=fx_q.close if fx_q else None,
        tw_2330_close=tw2330_q.close if tw2330_q else None,
        adr_change_pct=tsm_q.change_pct if tsm_q else None,
    )

    snapshot.data_gaps = gaps
    _assess_market_snapshot(snapshot, settings.thresholds, us_sessions, tw_sessions)

    if use_cache and include_tw_market and persist_history and not defer_persistence:
        try:
            _save_cache(mode, trade_date_tst, snapshot)
        except OSError as exc:
            logger.warning("Market snapshot cache write failed: %s", type(exc).__name__)
    return snapshot


def persist_market_snapshot(
    settings: AppSettings, snapshot: MarketSnapshot, mode: str, trade_date_tst: str,
) -> None:
    """Persist only snapshots that completed within the collection budget."""
    tw = snapshot.tw_market
    try:
        update_chips_history(tw.institutional, tw.margin, tw.futures, thresholds=settings.thresholds)
    except OSError as exc:
        snapshot.data_gaps.append(f"籌碼歷史寫入失敗（{type(exc).__name__}）")
        if snapshot.data_status == "HEALTHY":
            snapshot.data_status = "DEGRADED"
    try:
        _save_cache(mode, trade_date_tst, snapshot)
    except OSError as exc:
        logger.warning("Market snapshot cache write failed: %s", type(exc).__name__)


def build_mock_snapshot(settings: AppSettings, trade_date_tst: str, mode: str = "premarket") -> MarketSnapshot:
    """Deterministic offline mock snapshot for CI tests and --mock dry runs."""
    target = date.fromisoformat(trade_date_tst)
    prev_day = previous_us_equity_trading_day(target, settings.thresholds).isoformat()
    tw_date = target
    if mode == "premarket":
        tw_date = previous_taiwan_trading_day(target, settings.thresholds) or previous_taiwan_trading_day(target, None)
    snapshot = MarketSnapshot(
        captured_at_tst=f"{trade_date_tst} {'15:25' if mode == 'postmarket' else '07:25'}",
        data_status="HEALTHY",
        us_indices={
            "^GSPC": QuoteSnapshot(
                ticker="^GSPC", name="S&P 500", close=6085.40, prev_close=6035.10,
                change=50.30, change_pct=0.83, as_of_date=prev_day, source="mock",
            ),
            "^IXIC": QuoteSnapshot(
                ticker="^IXIC", name="Nasdaq Composite", close=19640.20, prev_close=19405.00,
                change=235.20, change_pct=1.21, as_of_date=prev_day, source="mock",
            ),
            "^DJI": QuoteSnapshot(
                ticker="^DJI", name="Dow Jones", close=44620.15, prev_close=44510.00,
                change=110.15, change_pct=0.25, as_of_date=prev_day, source="mock",
            ),
            "^SOX": QuoteSnapshot(
                ticker="^SOX", name="PHLX Semiconductor (費半)", close=5280.60, prev_close=5179.50,
                change=101.10, change_pct=1.95, as_of_date=prev_day, source="mock",
            ),
        },
        macro_indicators={
            "^VIX": QuoteSnapshot(
                ticker="^VIX", name="VIX 恐慌指數", close=15.42, prev_close=16.10,
                change=-0.68, change_pct=-4.22, as_of_date=prev_day, source="mock", unit="index",
            ),
            "^TNX": QuoteSnapshot(
                ticker="^TNX", name="美國 10 年期公債殖利率", close=4.36, prev_close=4.31,
                change=0.05, change_pct=1.16, as_of_date=prev_day, source="mock", unit="pct",
            ),
            "DX-Y.NYB": QuoteSnapshot(
                ticker="DX-Y.NYB", name="美元指數 (DXY)", close=105.82, prev_close=105.60,
                change=0.22, change_pct=0.21, as_of_date=prev_day, source="mock", unit="index",
            ),
            "TWD=X": QuoteSnapshot(
                ticker="TWD=X", name="USD/TWD 匯率", close=32.45, prev_close=32.40,
                change=0.05, change_pct=0.15, as_of_date=prev_day, source="mock", unit="fx",
            ),
            "JPY=X": QuoteSnapshot(
                ticker="JPY=X", name="USD/JPY 匯率", close=153.20, prev_close=152.90,
                change=0.30, change_pct=0.20, as_of_date=prev_day, source="mock", unit="fx",
            ),
            "NQ=F": QuoteSnapshot(
                ticker="NQ=F", name="那斯達克 100 期貨", close=21420.50, prev_close=21180.00,
                change=240.50, change_pct=1.14, as_of_date=prev_day, source="mock", unit="futures",
            ),
            "CL=F": QuoteSnapshot(
                ticker="CL=F", name="WTI 原油期貨", close=69.85, prev_close=70.10,
                change=-0.25, change_pct=-0.36, as_of_date=prev_day, source="mock", unit="usd",
            ),
        },
        us_tech_bellwethers={
            "TSM": QuoteSnapshot(
                ticker="TSM", name="台積電 ADR", close=196.40, prev_close=192.10,
                change=4.30, change_pct=2.24, as_of_date=prev_day, source="mock",
                tw_linked_group="晶圓代工與台股權值",
            ),
            "NVDA": QuoteSnapshot(
                ticker="NVDA", name="NVIDIA", close=142.80, prev_close=138.90,
                change=3.90, change_pct=2.81, as_of_date=prev_day, source="mock",
                tw_linked_group="AI 伺服器 ODM / 散熱 / CoWoS",
            ),
            "AVGO": QuoteSnapshot(
                ticker="AVGO", name="Broadcom", close=181.20, prev_close=178.00,
                change=3.20, change_pct=1.80, as_of_date=prev_day, source="mock",
                tw_linked_group="ASIC / 高速傳輸 / 矽光子",
            ),
            "AMD": QuoteSnapshot(
                ticker="AMD", name="AMD", close=145.10, prev_close=143.90,
                change=1.20, change_pct=0.83, as_of_date=prev_day, source="mock",
                tw_linked_group="先進製程 / AI 伺服器",
            ),
            "AAPL": QuoteSnapshot(
                ticker="AAPL", name="Apple", close=236.50, prev_close=235.80,
                change=0.70, change_pct=0.30, as_of_date=prev_day, source="mock",
                tw_linked_group="蘋概股與先進製程",
            ),
            "MSFT": QuoteSnapshot(
                ticker="MSFT", name="Microsoft", close=438.90, prev_close=434.20,
                change=4.70, change_pct=1.08, as_of_date=prev_day, source="mock",
                tw_linked_group="北美 CSP AI 資本支出",
            ),
        },
        tw_benchmarks={
            "^TWII": QuoteSnapshot(
                ticker="^TWII", name="台灣加權指數 (TAIEX)", close=23180.50, prev_close=23040.20,
                change=140.30, change_pct=0.61, as_of_date=tw_date.isoformat(), source="mock",
            ),
            "2330.TW": QuoteSnapshot(
                ticker="2330.TW", name="台積電", close=1075.00, prev_close=1065.00,
                change=10.00, change_pct=0.94, as_of_date=tw_date.isoformat(), source="mock",
            ),
        },
    )
    snapshot.tw_market = build_mock_tw_market_snapshot(settings, tw_date.isoformat(), include_tx_night=mode == "premarket")
    snapshot.tsm_adr = calculate_tsm_adr_premium(
        adr_close_usd=196.40,
        usd_twd=32.45,
        tw_2330_close=1075.00,
        adr_change_pct=2.24,
    )
    flags, score, level = detect_anomaly_flags(snapshot, settings.thresholds)
    snapshot.anomaly_flags = flags
    snapshot.baseline_tsi_score = score
    snapshot.baseline_alert_level = level  # type: ignore[assignment]
    return snapshot
