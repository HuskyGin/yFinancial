"""Taiwan exchange and MOPS collection with dated, source-specific parsers."""

from __future__ import annotations

import csv
import json
import logging
import math
import re
import time
import unicodedata
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Semaphore
from typing import Any
from urllib.parse import urlparse

import httpx

from src.calculators.market_metrics import previous_taiwan_trading_day
from src.config_loader import STATE_DIR, AppSettings, get_http_trust_env
from src.schemas.market import (
    MOPSAnnouncement,
    QuoteSnapshot,
    TWFuturesSnapshot,
    TWInstitutionalFlow,
    TWMarginSnapshot,
    TWMarketSnapshot,
    TXNightSessionSnapshot,
)

logger = logging.getLogger(__name__)

TWSE = "https://openapi.twse.com.tw/v1"
TWSE_WEB = "https://www.twse.com.tw/rwd/zh"
TPEX = "https://www.tpex.org.tw/openapi/v1"
TAIFEX = "https://openapi.taifex.com.tw/v1"
TAIFEX_MIS_QUOTE_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
TAIFEX_OPENAPI_DAILY_FUT_URL = f"{TAIFEX}/DailyMarketReportFut"
TW_HTTP_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504, 520, 522, 524})
TAIFEX_MIS_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0)
TW_HTTP_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.5)
# The project uses 億元 for monetary fields named *_bn.
TWD_PER_YI = 100_000_000
HISTORY_PATH = STATE_DIR / "tw_chips_history.json"
_HISTORY_LOCK = Lock()


def _text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()


def _number(value: Any) -> float | None:
    try:
        number = float(_text(value).replace(",", "").replace("−", "-"))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _date(value: Any) -> str | None:
    text = _text(value)
    matched = re.fullmatch(r"(\d{1,4})[-/年](\d{1,2})[-/月](\d{1,2})日?", text)
    if matched:
        year, month, day = map(int, matched.groups())
    elif text.isdigit() and len(text) in (7, 8):
        year, month, day = int(text[:-4]), int(text[-4:-2]), int(text[-2:])
    else:
        return None
    try:
        return date(year + 1911 if year < 1911 else year, month, day).isoformat()
    except ValueError:
        return None


def _rows(payload: Any) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        if _text(payload.get("stat", "OK")).upper() == "OK":
            return payload["data"]
    return []


def _records(payload: Any) -> list[dict]:
    fields = payload.get("fields") if isinstance(payload, dict) else None
    records = []
    for row in _rows(payload):
        if isinstance(row, dict):
            records.append({_text(key): value for key, value in row.items()})
        elif isinstance(fields, list) and isinstance(row, (list, tuple)):
            records.append(dict(zip(map(_text, fields), row)))
    return records


def _quote(
    ticker: str, name: str, close: float, change: float | None, day: str | None, source: str,
) -> QuoteSnapshot:
    prev = round(close - change, 4) if change is not None else None
    return QuoteSnapshot(
        ticker=ticker, name=name, close=close, change=change,
        prev_close=prev if prev and prev > 0 else None,
        change_pct=round(change / prev * 100, 2) if prev and prev > 0 and change is not None else None,
        as_of_date=day, source=source,
    )


def parse_twse_stock_day_all(
    payload: Any, as_of_date: str | None = None, *, otc: bool = False,
) -> dict[str, QuoteSnapshot]:
    """Parse exchange quote rows, keyed by canonical Yahoo ticker."""
    quotes = {}
    for row in _records(payload):
        code = _text(row.get("SecuritiesCompanyCode" if otc else "Code"))
        if not re.fullmatch(r"[0-9A-Z]{4,8}", code):
            continue
        close = _number(row.get("Close" if otc else "ClosingPrice"))
        if close is None or close <= 0:
            continue
        day = _date(row.get("Date")) or as_of_date
        ticker = f"{code}.{'TWO' if otc else 'TW'}"
        if ticker in quotes and (quotes[ticker].as_of_date or "") > (day or ""):
            continue
        quotes[ticker] = _quote(
            ticker, _text(row.get("CompanyName" if otc else "Name")) or code, close,
            _number(row.get("Change")), day, "TPEx" if otc else "TWSE",
        )
    return quotes


def parse_twse_mi_index_quotes(payload: Any, as_of_date: str | None = None) -> dict[str, QuoteSnapshot]:
    """Parse TWSE RWD MI_INDEX closing quotes for listed stocks and ETFs."""
    if not isinstance(payload, dict) or _text(payload.get("stat", "OK")).upper() != "OK":
        return {}
    day = _date(payload.get("date")) or as_of_date
    tables = payload.get("tables")
    if not isinstance(tables, list):
        return {}
    quotes: dict[str, QuoteSnapshot] = {}
    for table in tables:
        fields = table.get("fields") if isinstance(table, dict) else None
        if not isinstance(fields, list):
            continue
        headings = list(map(_text, fields))
        if "證券代號" not in headings or "收盤價" not in headings:
            continue
        for row in _records(table):
            code = _text(row.get("證券代號"))
            if not re.fullmatch(r"[0-9A-Z]{4,8}", code):
                continue
            close = _number(row.get("收盤價"))
            if close is None or close <= 0:
                continue
            diff = _number(row.get("漲跌價差"))
            sign_text = re.sub(r"<[^>]+>", "", _text(row.get("漲跌(+/-)"))).strip()
            if diff is None or "X" in sign_text.upper():
                change = None
            elif "-" in sign_text and "+" not in sign_text:
                change = -abs(diff)
            elif "+" in sign_text:
                change = abs(diff)
            elif diff == 0:
                change = 0.0
            else:
                change = diff
            ticker = f"{code}.TW"
            quotes[ticker] = _quote(ticker, _text(row.get("證券名稱")) or code, close, change, day, "TWSE")
    return quotes


def parse_twse_bfi82u(payload: Any, trade_date: str | None = None) -> TWInstitutionalFlow:
    totals: dict[str, float] = {}
    dealers: dict[str, float] = {}
    fields = payload.get("fields") if isinstance(payload, dict) else None
    net_column = next(
        (i for i, key in enumerate(fields) if _text(key) in {"買賣差額", "買賣超金額"}), 3,
    ) if isinstance(fields, list) else 3
    for row in _rows(payload):
        if isinstance(row, dict):
            label = _text(row.get("單位名稱"))
            amount = _number(row.get("買賣差額", row.get("買賣超金額")))
        elif isinstance(row, (list, tuple)) and len(row) > net_column:
            label, amount = _text(row[0]), _number(row[net_column])
        else:
            continue
        if amount is None:
            continue
        if label.startswith("外資及陸資") or label in {"外資", "外陸資"}:
            totals["foreign_net_bn"] = amount
        elif label.startswith("投信"):
            totals["trust_net_bn"] = amount
        elif label == "自營商" or label == "自營商合計":
            totals["dealer_net_bn"] = amount
        elif label.startswith("自營商"):
            dealers[label] = amount
        elif label in {"合計", "三大法人合計"}:
            totals["total_net_bn"] = amount
    if len(dealers) >= 2:
        totals.setdefault("dealer_net_bn", sum(dealers.values()))
    if not totals:
        return TWInstitutionalFlow()
    if all(key in totals for key in ("foreign_net_bn", "trust_net_bn", "dealer_net_bn")):
        totals.setdefault("total_net_bn", sum(totals.values()))
    day = _date(payload.get("date")) if isinstance(payload, dict) else None
    return TWInstitutionalFlow(trade_date=day or trade_date, **{
        key: value / TWD_PER_YI for key, value in totals.items()
    })


def parse_twse_mi_margn(payload: Any, trade_date: str | None = None) -> TWMarginSnapshot:
    """Read the summary table. Per-security margin share counts cannot infer cash."""
    if isinstance(payload, dict) and _text(payload.get("stat", "OK")).upper() != "OK":
        return TWMarginSnapshot()
    tables = [payload]
    if isinstance(payload, dict) and isinstance(payload.get("tables"), list):
        tables.extend(payload["tables"])
    values: dict[str, float | int | None] = {}
    for table in tables:
        fields = table.get("fields") if isinstance(table, dict) else None
        headings = list(map(_text, fields)) if isinstance(fields, list) else []
        prev_col = headings.index("前日餘額") if "前日餘額" in headings else 4
        today_col = headings.index("今日餘額") if "今日餘額" in headings else 5
        for row in _rows(table):
            if isinstance(row, dict):
                normalized = {_text(k): v for k, v in row.items()}
                label = _text(normalized.get("項目"))
                prev, today = map(_number, (normalized.get("前日餘額"), normalized.get("今日餘額")))
            elif isinstance(row, (list, tuple)) and len(row) > max(prev_col, today_col):
                label = _text(row[0])
                prev, today = _number(row[prev_col]), _number(row[today_col])
            else:
                continue
            if today is None:
                continue
            change = today - prev if prev is not None else None
            if label.startswith("融資金額") and ("仟元" in label or "千元" in label):
                values["margin_balance_bn"] = today * 1_000 / TWD_PER_YI
                values["margin_change_bn"] = change * 1_000 / TWD_PER_YI if change is not None else None
            elif label.startswith("融券") and ("交易單位" in label or "(張)" in label or "(股)" in label):
                multiplier = 1 if "(股)" in label else 1_000
                values["short_balance_shares"] = int(today * multiplier)
                values["short_change_shares"] = int(change * multiplier) if change is not None else None
    if not values:
        return TWMarginSnapshot()
    day = _date(payload.get("date")) if isinstance(payload, dict) else None
    return TWMarginSnapshot(trade_date=day or trade_date, **values)


def parse_taifex_foreign_tx(payload: Any, trade_date: str | None = None) -> TWFuturesSnapshot:
    """Select the most recent foreign TX net OI on or before the cutoff."""
    if isinstance(payload, str):
        payload = list(csv.DictReader(payload.lstrip("\ufeff").splitlines()))
    dated_oi: dict[str, int] = {}
    for row in _records(payload):
        contract = _text(row.get("ContractCode", row.get("商品名稱"))).replace("臺", "台")
        investor = _text(row.get("Item", row.get("身份別", row.get("身分別"))))
        if contract not in {"TX", "台股期貨"} or not investor.startswith("外資"):
            continue
        day = _date(row.get("Date", row.get("日期")))
        oi = _number(row.get("OpenInterest(Net)", row.get("未平倉餘額多空淨額口數")))
        if oi is None:
            long = _number(row.get("多方未平倉口數", row.get("OpenInterest(Long)")))
            short = _number(row.get("空方未平倉口數", row.get("OpenInterest(Short)")))
            if long is not None and short is not None:
                oi = long - short
        if day and (trade_date is None or day <= trade_date) and oi is not None:
            dated_oi[day] = int(oi)
    if not dated_oi:
        return TWFuturesSnapshot()
    latest, *previous = sorted(dated_oi, reverse=True)
    return TWFuturesSnapshot(
        trade_date=latest, foreign_tx_net_oi=dated_oi[latest],
        foreign_tx_oi_change=dated_oi[latest] - dated_oi[previous[0]] if previous else None,
    )


def parse_mops_announcements(payload: Any, tracked_codes: Collection[str]) -> list[MOPSAnnouncement]:
    announcements = {}
    for row in _records(payload):
        code = _text(row.get("公司代號", row.get("公司代碼")))
        subject = _text(row.get("主旨"))
        day = _date(row.get("發言日期", row.get("發言日")))
        company = _text(row.get("公司名稱", row.get("公司簡稱")))
        category = "重訊"
        revenue = _number(row.get("營業收入-當月營收"))
        if not subject and revenue is not None:
            day = _date(row.get("出表日期"))
            category = "月營收"
            month = _text(row.get("資料年月"))
            yoy = _number(row.get("營業收入-去年同月增減(%)"))
            subject = f"{month} 月營收 {revenue:,.0f} 仟元"
            if yoy is not None:
                subject += f"，年變動 {yoy:+.2f}%"
        if code in tracked_codes and subject and day and company:
            announcement = MOPSAnnouncement(
                code=code, company=company, subject=subject, date_tst=day, category=category,
            )
            announcements[(code, day, subject)] = announcement
    return sorted(announcements.values(), key=lambda row: row.date_tst, reverse=True)


def load_chips_history(path: Path = HISTORY_PATH) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {day: row for day, row in raw.items() if _date(day) == day and isinstance(row, dict)}


def _update_history_values(
    history: dict[str, dict[str, Any]],
    snapshot_inst: TWInstitutionalFlow,
    snapshot_margin: TWMarginSnapshot,
    snapshot_futures: TWFuturesSnapshot,
    thresholds: dict[str, Any] | None = None,
    max_days: int = 20,
) -> None:
    for key, model in (
        ("institutional", snapshot_inst), ("margin", snapshot_margin), ("futures", snapshot_futures),
    ):
        if model.trade_date:
            row = history.setdefault(model.trade_date, {})
            current = row.get(key)
            previous = current if isinstance(current, dict) else {}
            row[key] = {**previous, **model.model_dump(exclude_none=True)}

    day = snapshot_inst.trade_date
    if day:
        for side in ("foreign", "trust"):
            current_value = getattr(snapshot_inst, f"{side}_net_bn")
            sign = (1 if current_value > 0 else -1) if current_value else 0
            streak = 0
            expected = date.fromisoformat(day)
            for _ in range(max_days):
                item = history.get(expected.isoformat(), {}).get("institutional")
                value = _number(item.get(f"{side}_net_bn")) if isinstance(item, dict) else None
                if not sign or not value or sign * value <= 0:
                    break
                streak += sign
                expected = previous_taiwan_trading_day(expected, thresholds)
                if expected is None:
                    break
            setattr(snapshot_inst, f"{side}_streak_days", streak)
        history[day]["institutional"].update(
            foreign_streak_days=snapshot_inst.foreign_streak_days,
            trust_streak_days=snapshot_inst.trust_streak_days,
        )

    futures_day = snapshot_futures.trade_date
    if futures_day and snapshot_futures.foreign_tx_net_oi is not None and snapshot_futures.foreign_tx_oi_change is None:
        previous = previous_taiwan_trading_day(date.fromisoformat(futures_day), thresholds)
        item = history.get(previous.isoformat(), {}).get("futures") if previous else None
        previous_oi = _number(item.get("foreign_tx_net_oi")) if isinstance(item, dict) else None
        if previous_oi is not None:
            snapshot_futures.foreign_tx_oi_change = snapshot_futures.foreign_tx_net_oi - int(previous_oi)
            history[futures_day]["futures"]["foreign_tx_oi_change"] = snapshot_futures.foreign_tx_oi_change


def update_chips_history(
    snapshot_inst: TWInstitutionalFlow,
    snapshot_margin: TWMarginSnapshot,
    snapshot_futures: TWFuturesSnapshot,
    path: Path = HISTORY_PATH,
    max_days: int = 20,
    *,
    thresholds: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    if max_days < 1:
        raise ValueError("max_days must be positive")
    with _HISTORY_LOCK:
        history = load_chips_history(path)
        _update_history_values(history, snapshot_inst, snapshot_margin, snapshot_futures, thresholds, max_days)
        history = {day: history[day] for day in sorted(history)[-max_days:]}
        if any(item.trade_date is not None for item in (snapshot_inst, snapshot_margin, snapshot_futures)):
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
                mode="w", encoding="utf-8",
            ) as handle:
                temp_path = Path(handle.name)
                try:
                    json.dump(history, handle, ensure_ascii=False, indent=2, allow_nan=False)
                    handle.write("\n")
                except Exception:
                    handle.close()
                    temp_path.unlink(missing_ok=True)
                    raise
            try:
                temp_path.replace(path)
            finally:
                temp_path.unlink(missing_ok=True)
        return history


def _fmtqik(payload: Any, cutoff: str) -> tuple[QuoteSnapshot | None, float | None]:
    dated = []
    for row in _records(payload):
        day = _date(row.get("Date", row.get("日期")))
        close = _number(row.get("TAIEX", row.get("發行量加權股價指數")))
        if day and day <= cutoff and close is not None and close > 0:
            dated.append((day, close, row))
    if not dated:
        return None, None
    day, close, row = max(dated, key=lambda item: item[0])
    value = _number(row.get("TradeValue", row.get("成交金額")))
    return (
        _quote("^TWII", "台灣加權指數 (TAIEX)", close, _number(row.get("Change", row.get("漲跌點數"))), day, "TWSE"),
        value / TWD_PER_YI if value is not None else None,
    )


def _otc_index(payload: Any, cutoff: str) -> QuoteSnapshot | None:
    quotes = []
    for row in _records(payload):
        day = _date(row.get("Date"))
        close = _number(row.get("Close", row.get("Index", row.get("IndexClose", row.get("ClosingIndex")))))
        if day and day <= cutoff and close is not None and close > 0:
            quotes.append(_quote("^TWOII", "櫃買指數", close, _number(row.get("Change")), day, "TPEx"))
    quotes.sort(key=lambda quote: quote.as_of_date or "", reverse=True)
    if not quotes:
        return None
    latest = quotes[0]
    if len(quotes) > 1 and latest.change is None and latest.close and quotes[1].close:
        return _quote("^TWOII", "櫃買指數", latest.close, round(latest.close - quotes[1].close, 4), latest.as_of_date, "TPEx")
    return latest


def _otc_flows(payload: Any, tracked: Collection[str], cutoff: str) -> dict[str, int]:
    """Return TPEx per-security foreign/trust/dealer net shares, without mixing with TWSE cash totals."""
    flows = {}
    for row in _records(payload):
        code = _text(row.get("SecuritiesCompanyCode", row.get("Code")))
        day = _date(row.get("Date"))
        net = _number(row.get("TotalDifference", row.get("TotalNetBuySell", row.get("NetBuySell"))))
        if code in tracked and day == cutoff and net is not None:
            flows[code] = int(net)
    return flows


def parse_taifex_mis_tx_night(
    payload: Any, target_date_tst: str, prev_tw_date_tst: str,
) -> tuple[TXNightSessionSnapshot | None, str]:
    if not isinstance(payload, dict) or str(payload.get("RtCode", "")).strip() != "0":
        return None, "MIS 回應狀態異常"
    data = payload.get("RtData")
    rows = data.get("QuoteList") if isinstance(data, dict) else None
    prev = date.fromisoformat(prev_tw_date_tst)
    candidates = []
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict):
            continue
        symbol = _text(item.get("SymbolID"))
        match = re.fullmatch(r"TXF([A-L])(\d)-M", symbol)
        if not match:
            continue
        year = prev.year // 10 * 10 + int(match[2])
        if year < prev.year - 1:
            year += 10
        month = ord(match[1]) - ord("A") + 1
        if (year, month) >= (prev.year, prev.month):
            candidates.append(((year, month), symbol, item))
    if not candidates:
        return None, "MIS 無台指期單月近月合約"
    _, symbol, item = min(candidates, key=lambda candidate: candidate[0])
    day = _date(item.get("CDate"))
    raw_time = _text(item.get("CTime"))
    clock = ""
    if raw_time:
        if not re.fullmatch(r"(?:[0-9]{5,6}|[0-9]{1,2}:[0-9]{2}:[0-9]{2})", raw_time):
            return None, "MIS 報價時間無效"
        clock = raw_time.replace(":", "").zfill(6)
        if not re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d[0-5]\d", clock):
            return None, "MIS 報價時間無效"
    if day != prev_tw_date_tst and not (day == target_date_tst and clock and clock < "060000"):
        return None, "MIS 報價日期或時間不屬於本次夜盤"
    last, ref, volume = (_number(item.get(k)) for k in ("CLastPrice", "CRefPrice", "CTotalVolume"))
    if not last or last <= 0 or not ref or ref <= 0 or not volume or volume <= 0:
        return None, "MIS 近月成交價、參考價或成交量無效"
    return TXNightSessionSnapshot(
        contract=symbol, close=last, ref_price=ref, change=round(last - ref, 2),
        change_pct=(last - ref) / ref * 100, volume=int(volume), as_of_date=day,
        quote_time_tst=f"{clock[:2]}:{clock[2:4]}:{clock[4:]}" if clock else None,
        session_status=_text(item.get("Status")) or None,
    ), ""


def parse_taifex_openapi_tx_night(payload: Any, target_date_tst: str) -> tuple[TXNightSessionSnapshot | None, str]:
    candidates = []
    for row in _records(payload):
        month = _text(row.get("ContractMonth(Week)"))
        if (_date(row.get("Date")) != target_date_tst or _text(row.get("Contract")) != "TX"
                or _text(row.get("TradingSession")) != "盤後" or not re.fullmatch(r"\d{6}", month)):
            continue
        candidates.append((month, row))
    if not candidates:
        return None, "OpenAPI 無指定交易日台指期盤後資料"
    month, row = min(candidates, key=lambda candidate: candidate[0])
    last, change, volume = (_number(row.get(k)) for k in ("Last", "Change", "Volume"))
    if not last or last <= 0 or change is None or last - change <= 0 or not volume or volume <= 0:
        return None, "OpenAPI 近月成交價、漲跌或成交量無效"
    ref = last - change
    return TXNightSessionSnapshot(
        contract=f"TX {month}", close=last, ref_price=ref, change=round(change, 2),
        change_pct=change / ref * 100, volume=int(volume), as_of_date=target_date_tst,
        source="TAIFEX OpenAPI",
    ), ""


def collect_tx_night_session(
    target_date_tst: str, prev_tw_date_tst: str, *, client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[TXNightSessionSnapshot | None, str | None, bool]:
    if client is None:
        with httpx.Client(timeout=10.0, trust_env=get_http_trust_env()) as owned:
            return collect_tx_night_session(target_date_tst, prev_tw_date_tst, client=owned, sleep_fn=sleep_fn)
    headers = {
        "User-Agent": "Mozilla/5.0 yFinancial/2", "Accept": "application/json, text/plain, */*",
        "Origin": "https://mis.taifex.com.tw",
        "Referer": "https://mis.taifex.com.tw/futures/AfterHoursSession/EquityIndices/FuturesDomestic/",
    }
    query = {"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "",
             "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    transport_error = False
    for attempt in range(len(TAIFEX_MIS_RETRY_BACKOFF_SECONDS) + 1):
        try:
            response = client.post(TAIFEX_MIS_QUOTE_URL, json=query, headers=headers)
            response.raise_for_status()
            night, reason = parse_taifex_mis_tx_night(response.json(), target_date_tst, prev_tw_date_tst)
            if night:
                return night, None, transport_error
            break
        except httpx.HTTPStatusError as exc:
            reason = f"MIS HTTP {exc.response.status_code}"
            transport_error = True
            if exc.response.status_code not in TW_HTTP_RETRYABLE_STATUSES:
                break
        except (httpx.HTTPError, ValueError) as exc:
            reason = f"MIS 傳輸或格式錯誤（{type(exc).__name__}）"
            transport_error = True
        if attempt < len(TAIFEX_MIS_RETRY_BACKOFF_SECONDS):
            sleep_fn(TAIFEX_MIS_RETRY_BACKOFF_SECONDS[attempt])
    logger.info("台指期夜盤改查 OpenAPI：%s", reason)
    try:
        response = client.get(TAIFEX_OPENAPI_DAILY_FUT_URL)
        response.raise_for_status()
        night, fallback_reason = parse_taifex_openapi_tx_night(response.json(), target_date_tst)
    except (httpx.HTTPError, ValueError) as exc:
        night, fallback_reason = None, f"OpenAPI 傳輸或格式錯誤（{type(exc).__name__}）"
    return night, None if night else f"{reason}；{fallback_reason}", transport_error


def collect_tw_market_snapshot(
    settings: AppSettings,
    trade_date_tst: str,
    persist_history: bool = True,
    *,
    night_trade_date_tst: str | None = None,
) -> TWMarketSnapshot:
    """Collect dated Taiwan exchange snapshots and fill missing prices from Yahoo."""
    # Lazy import shares the existing Yahoo batching logic without a module import cycle.
    from src.collectors.market_data import _fetch_yfinance_batch

    cutoff = date.fromisoformat(trade_date_tst)
    compact_date = cutoff.strftime("%Y%m%d")
    snapshot = TWMarketSnapshot()
    watchlist = settings.watchlist
    tracked = {
        item.get("code", item["ticker"].split(".")[0])
        for group in ("tw_benchmarks", "tw_ai_supply_chain", "tw_core_etfs")
        for item in watchlist.get(group, [])
        if item["ticker"].endswith((".TW", ".TWO"))
    }

    tpex_host = urlparse(TPEX).netloc
    tpex_limit = Semaphore(1)
    with httpx.Client(
        timeout=httpx.Timeout(20.0, connect=10.0),
        trust_env=get_http_trust_env(), headers={"User-Agent": "Mozilla/5.0 yFinancial/2"},
    ) as client:
        def fetch(url: str, params: dict | None = None, *, csv_form: dict | None = None) -> tuple[Any, str]:
            # 同域退避期间也持有信号量，避免下一个请求立即触发限流。
            with tpex_limit if urlparse(url).netloc == tpex_host else nullcontext():
                backoff = TW_HTTP_RETRY_BACKOFF_SECONDS[:2]
                for attempt in range(len(backoff) + 1):
                    try:
                        return fetch_once(url, params, csv_form)
                    except httpx.HTTPStatusError as exc:
                        status = exc.response.status_code
                        reason = f"HTTP {status}"
                        if status not in TW_HTTP_RETRYABLE_STATUSES:
                            break
                    except httpx.TransportError as exc:
                        reason = type(exc).__name__
                    except (httpx.HTTPError, ValueError) as exc:
                        return None, type(exc).__name__
                    if attempt < len(backoff):
                        time.sleep(backoff[attempt])
                return None, reason

        def fetch_once(url: str, params: dict | None, csv_form: dict | None) -> tuple[Any, str]:
            response = client.get(url, params=params) if csv_form is None else client.post(url, data=csv_form)
            response.raise_for_status()
            if csv_form is None:
                value = response.json()
            else:
                try:
                    value = response.content.decode("utf-8-sig")
                except UnicodeDecodeError:
                    value = response.content.decode("cp950")
            return (value, "") if value else (None, "無資料")

        requests = {
            "TWSE STOCK_DAY_ALL": (f"{TWSE}/exchangeReport/STOCK_DAY_ALL", None),
            "TWSE FMTQIK": (f"{TWSE}/exchangeReport/FMTQIK", None),
            "TWSE BFI82U": (f"{TWSE_WEB}/fund/BFI82U", {"response": "json", "type": "day", "dayDate": compact_date}),
            "TWSE MI_MARGN": (f"{TWSE}/exchangeReport/MI_MARGN", None),
            "TWSE MI_MARGN 信用交易統計": (f"{TWSE_WEB}/marginTrading/MI_MARGN", {"response": "json", "selectType": "MS", "date": compact_date}),
            "TPEx 上櫃行情": (f"{TPEX}/tpex_mainboard_quotes", None),
            "TAIFEX 外資台股期貨": (f"{TAIFEX}/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate", None),
            "MOPS 上市重訊": (f"{TWSE}/opendata/t187ap04_L", None),
            "MOPS 上市月營收": (f"{TWSE}/opendata/t187ap05_L", None),
            "TPEx 三大法人明細": (f"{TPEX}/tpex_3insti_daily_trading", None),
            "TPEx 櫃買指數": (f"{TPEX}/tpex_index", None),
            "MOPS 上櫃重訊": (f"{TPEX}/mopsfin_t187ap04_O", None),
        }
        with ThreadPoolExecutor(max_workers=6) as pool:
            pending = {name: pool.submit(fetch, *args) for name, args in requests.items()}
            responses = {name: task.result() for name, task in pending.items()}

        def payload(name: str) -> Any:
            result, reason = responses[name]
            if reason:
                snapshot.data_gaps.append(f"{name}：{reason}")
            return result

        def check_date(name: str, day: str | None, *, recovered: bool = False) -> None:
            reason = responses[name][1]
            if not reason and day == trade_date_tst:
                return
            explanation = reason or (f"最新資料 {day}" if day else "本交易日無資料")
            # Keep transport failures visible even when another source fills the data.
            if recovered and reason in ("", "無資料"):
                logger.info("%s：%s，已由備援取得 %s 資料", name, explanation, trade_date_tst)
            else:
                snapshot.data_gaps.append(f"{name}：{explanation}")

        name = "TWSE FMTQIK"
        snapshot.taiex_index, snapshot.taiex_turnover_bn = _fmtqik(responses[name][0], trade_date_tst)
        taiex_day = snapshot.taiex_index.as_of_date if snapshot.taiex_index else None
        if taiex_day != trade_date_tst:
            historical, reason = fetch(
                f"{TWSE_WEB}/afterTrading/FMTQIK",
                {"response": "json", "date": compact_date},
            )
            quote, turnover = _fmtqik(historical, trade_date_tst)
            if quote and (quote.as_of_date or "") >= (taiex_day or ""):
                snapshot.taiex_index, snapshot.taiex_turnover_bn = quote, turnover
            recovered = quote is not None and quote.as_of_date == trade_date_tst
            check_date(name, taiex_day, recovered=recovered)
            if not recovered:
                snapshot.data_gaps.append(f"TWSE FMTQIK 歷史行情：{reason or '本交易日無資料'}")

        inst = parse_twse_bfi82u(responses["TWSE BFI82U"][0])
        check_date("TWSE BFI82U", inst.trade_date)
        if inst.trade_date and inst.trade_date <= trade_date_tst:
            snapshot.institutional = inst

        raw_margin = payload("TWSE MI_MARGN")
        margin = parse_twse_mi_margn(responses["TWSE MI_MARGN 信用交易統計"][0])
        margin_day = margin.trade_date
        if not margin.trade_date:
            # The ordinary OpenAPI generally exposes per-security data only.
            margin = parse_twse_mi_margn(raw_margin)
        if raw_margin is not None and not _rows(raw_margin):
            snapshot.data_gaps.append("TWSE MI_MARGN：個股資料為空")
        check_date("TWSE MI_MARGN 信用交易統計", margin_day, recovered=margin.trade_date == trade_date_tst)
        if margin.trade_date and margin.trade_date <= trade_date_tst:
            snapshot.margin = margin

        name = "TAIFEX 外資台股期貨"
        futures = parse_taifex_foreign_tx(responses[name][0], trade_date_tst)
        futures_day = futures.trade_date
        if futures.trade_date != trade_date_tst or futures.foreign_tx_oi_change is None:
            csv_data, reason = fetch(
                "https://www.taifex.com.tw/cht/3/futContractsDateDown",
                csv_form={"queryStartDate": (cutoff - timedelta(days=7)).strftime("%Y/%m/%d"),
                          "queryEndDate": cutoff.strftime("%Y/%m/%d"), "commodityId": ""},
            )
            historical = parse_taifex_foreign_tx(csv_data, trade_date_tst)
            if historical.trade_date and historical.trade_date >= (futures.trade_date or ""):
                futures = historical
            if futures.trade_date != trade_date_tst:
                snapshot.data_gaps.append(f"TAIFEX 歷史外資台股期貨：{reason or '本交易日無資料'}")
        check_date(name, futures_day, recovered=futures.trade_date == trade_date_tst)
        snapshot.futures = futures

        official_quotes = {}
        quote_endpoints = {"TWSE STOCK_DAY_ALL": ".TW", "TPEx 上櫃行情": ".TWO"}
        official_quote_dates = {}
        for name, suffix in quote_endpoints.items():
            parsed = parse_twse_stock_day_all(responses[name][0], otc=suffix == ".TWO")
            eligible = {ticker: quote for ticker, quote in parsed.items() if quote.as_of_date and quote.as_of_date <= trade_date_tst}
            official_quote_dates[name] = max((q.as_of_date for q in eligible.values()), default=None)
            official_quotes.update(eligible)
        if official_quote_dates.get("TWSE STOCK_DAY_ALL") != trade_date_tst:
            mi_index_payload, _ = fetch(
                f"{TWSE_WEB}/afterTrading/MI_INDEX",
                {"response": "json", "date": compact_date, "type": "ALLBUT0999"},
            )
            mi_quotes = parse_twse_mi_index_quotes(mi_index_payload)
            mi_eligible = {
                ticker: quote for ticker, quote in mi_quotes.items()
                if quote.as_of_date and quote.as_of_date <= trade_date_tst
            }
            for ticker, quote in mi_eligible.items():
                existing = official_quotes.get(ticker)
                if existing is None or (quote.as_of_date or "") > (existing.as_of_date or ""):
                    official_quotes[ticker] = quote
            mi_latest = max((q.as_of_date for q in mi_eligible.values()), default=None)
            if mi_latest and (mi_latest > (official_quote_dates.get("TWSE STOCK_DAY_ALL") or "")):
                official_quote_dates["TWSE STOCK_DAY_ALL"] = mi_latest

        otc_flows = responses["TPEx 三大法人明細"][0]
        snapshot.otc_institutional_net_shares = _otc_flows(otc_flows, tracked, trade_date_tst)
        check_date("TPEx 三大法人明細", max((_date(row.get("Date")) or "" for row in _records(otc_flows)), default=None))
        snapshot.otc_index = _otc_index(responses["TPEx 櫃買指數"][0], trade_date_tst)
        otc_day = snapshot.otc_index.as_of_date if snapshot.otc_index else None

        announcements = {}
        for name in ("MOPS 上市重訊", "MOPS 上市月營收", "MOPS 上櫃重訊"):
            raw = payload(name)
            if raw is not None and not _rows(raw):
                snapshot.data_gaps.append(f"{name}：無資料")
            for announcement in parse_mops_announcements(raw, tracked):
                if announcement.date_tst <= trade_date_tst:
                    key = (announcement.code, announcement.date_tst, announcement.subject)
                    announcements[key] = announcement
        if night_trade_date_tst:
            night, reason, _ = collect_tx_night_session(night_trade_date_tst, trade_date_tst, client=client)
            snapshot.tx_night = night
            snapshot.tx_night_unavailable_reason = reason
            if night is None:
                snapshot.data_gaps.append(f"TAIFEX 台指期夜盤：{reason}")

        snapshot.mops_highlights = sorted(
            announcements.values(), key=lambda item: item.date_tst, reverse=True,
        )[:12]

    groups = (
        (snapshot.ai_supply_chain, watchlist.get("tw_ai_supply_chain", [])),
        (snapshot.core_etfs, watchlist.get("tw_core_etfs", [])),
    )
    missing = [
        item["ticker"] for _, group in groups for item in group
        if item["ticker"] not in official_quotes or official_quotes[item["ticker"]].as_of_date != trade_date_tst
    ]
    if otc_day != trade_date_tst:
        missing.append("^TWOII")
    fallback = _fetch_yfinance_batch(missing, end_date=trade_date_tst) if missing else {}

    def best_quote(ticker: str, name: str, official: QuoteSnapshot | None) -> QuoteSnapshot:
        raw = fallback.get(ticker)
        price = _number(raw.get("close")) if raw else None
        if raw and price is not None and price > 0 and (not official or raw["as_of_date"] > (official.as_of_date or "")):
            return QuoteSnapshot(ticker=ticker, name=name, source="yfinance", **raw)
        if official:
            return official.model_copy(update={"name": name})
        return QuoteSnapshot(ticker=ticker, name=name, source="unavailable", flag="DATA_MISSING")

    otc_quote = best_quote("^TWOII", "櫃買指數", snapshot.otc_index)
    snapshot.otc_index = otc_quote if otc_quote.close is not None else None
    check_date("TPEx 櫃買指數", otc_day, recovered=otc_quote.as_of_date == trade_date_tst)
    if snapshot.otc_index is None:
        snapshot.data_gaps.append("櫃買指數無可用收盤行情")
    for bucket, group in groups:
        for item in group:
            ticker = item["ticker"]
            quote = best_quote(ticker, item["name"], official_quotes.get(ticker))
            bucket[ticker] = quote
            if quote.close is None:
                snapshot.data_gaps.append(f"{ticker} 無可用收盤報價")
            elif quote.as_of_date != trade_date_tst:
                snapshot.data_gaps.append(f"{ticker} 最新收盤 {quote.as_of_date}，當日報價未更新")

    for name, suffix in quote_endpoints.items():
        exchange_quotes = [quote for bucket, _ in groups for ticker, quote in bucket.items() if ticker.endswith(suffix)]
        recovered = bool(exchange_quotes) and all(
            quote.as_of_date == trade_date_tst and quote.close is not None
            for quote in exchange_quotes
        )
        check_date(name, official_quote_dates[name], recovered=recovered)

    dates = (
        snapshot.taiex_index.as_of_date if snapshot.taiex_index else None,
        snapshot.otc_index.as_of_date if snapshot.otc_index else None, snapshot.institutional.trade_date,
        snapshot.margin.trade_date, snapshot.futures.trade_date,
        *(item.as_of_date for group, _ in groups for item in group.values()),
    )
    snapshot.as_of_date = max((day for day in dates if day), default=None)
    if persist_history:
        try:
            update_chips_history(
                snapshot.institutional, snapshot.margin, snapshot.futures, thresholds=settings.thresholds,
            )
        except OSError as exc:
            snapshot.data_gaps.append(f"籌碼歷史寫入失敗（{type(exc).__name__}）")
    else:
        history = load_chips_history()
        _update_history_values(
            history, snapshot.institutional, snapshot.margin, snapshot.futures, settings.thresholds,
        )
    return snapshot


def build_mock_tw_market_snapshot(
    settings: AppSettings, trade_date_tst: str, *, include_tx_night: bool = False,
) -> TWMarketSnapshot:
    prices = {
        "2330": (1075, 10), "3711": (163, -1.5), "3131": (1580, 30), "3583": (436, 2),
        "2317": (185, 3), "2382": (282, 4), "3231": (108, 1), "6669": (2450, 35),
        "2376": (257, -3), "3017": (680, 20), "3324": (619, 6), "2308": (398, 5),
        "2383": (625, 5), "2345": (730, -10), "2454": (1385, -5),
        "0050": (55.8, 0.45), "006208": (110.9, 0.8), "00891": (18.9, 0.19),
        "00878": (21.5, 0.12), "00679B": (27.7, -0.1),
    }

    def quotes(group: str) -> dict[str, QuoteSnapshot]:
        return {
            item["ticker"]: _quote(item["ticker"], item["name"], *prices[item["code"]], trade_date_tst, "mock")
            for item in settings.watchlist.get(group, [])
            if item["code"] in prices
        }

    supply = quotes("tw_ai_supply_chain")
    return TWMarketSnapshot(
        tx_night=TXNightSessionSnapshot(
            contract="TXFA7-M", close=23320.0, ref_price=23180.0, change=140.0, change_pct=0.60,
            volume=35406, as_of_date=trade_date_tst, quote_time_tst="04:59:59", session_status="TC", source="mock",
        ) if include_tx_night else None,
        as_of_date=trade_date_tst,
        taiex_turnover_bn=3942.63,
        taiex_index=_quote("^TWII", "台灣加權指數 (TAIEX)", 23180.50, 140.30, trade_date_tst, "mock"),
        otc_index=_quote("^TWOII", "櫃買指數", 258.25, 0.78, trade_date_tst, "mock"),
        institutional=TWInstitutionalFlow(
            trade_date=trade_date_tst, foreign_net_bn=105.2, trust_net_bn=18.7,
            dealer_net_bn=-12.3, total_net_bn=111.6, foreign_streak_days=3, trust_streak_days=2, source="mock",
        ),
        margin=TWMarginSnapshot(
            trade_date=trade_date_tst, margin_balance_bn=3232.4, margin_change_bn=8.1,
            short_balance_shares=291_860_000, short_change_shares=-1_480_000, source="mock",
        ),
        futures=TWFuturesSnapshot(
            trade_date=trade_date_tst, foreign_tx_net_oi=-28_760, foreign_tx_oi_change=680, source="mock",
        ),
        ai_supply_chain=supply,
        core_etfs=quotes("tw_core_etfs"),
        mops_highlights=[
            MOPSAnnouncement(code="2330", company="台積電", subject="模擬公告：法說會時程觀察", date_tst=trade_date_tst),
        ] if "2330.TW" in supply else [],
    )
