"""Offline tests reproducing the public exchange payload structures."""

from datetime import date, timedelta

import httpx
import pytest

from src.calculators.market_metrics import detect_anomaly_flags
from src.collectors import tw_market_data
from src.collectors.tw_market_data import (
    load_chips_history,
    parse_mops_announcements,
    parse_taifex_foreign_tx,
    parse_twse_bfi82u,
    parse_twse_mi_margn,
    parse_twse_stock_day_all,
    update_chips_history,
)
from src.config_loader import load_settings
from src.schemas.market import MarketSnapshot, TWFuturesSnapshot, TWInstitutionalFlow, TWMarginSnapshot


def test_twse_and_tpex_quote_parsers():
    listed = parse_twse_stock_day_all([
        {"Date": "1151207", "Code": "0050", "Name": "元大台灣50", "ClosingPrice": "55.80", "Change": "+0.45"},
        {"Date": "1151207", "Code": "2330", "Name": "台積電", "ClosingPrice": "1,050.00", "Change": "-10.00"},
        {"Date": "1151207", "Code": "2317", "Name": "鴻海", "ClosingPrice": "--", "Change": "--"},
        None,
    ])
    assert set(listed) == {"0050.TW", "2330.TW"}
    assert listed["2330.TW"].as_of_date == "2026-12-07"
    assert listed["2330.TW"].prev_close == 1060
    assert listed["2330.TW"].change_pct == -0.94

    otc = parse_twse_stock_day_all([{
        "Date": "1151207", "SecuritiesCompanyCode": "00679B", "CompanyName": "元大美債20年",
        "Close": "26.79", "Change": "+0.25",
    }], otc=True)
    assert otc["00679B.TWO"].prev_close == 26.54
    assert otc["00679B.TWO"].source == "TPEx"


def test_bfi82u_aggregates_dealers_and_excludes_foreign_dealers():
    payload = {
        "stat": "OK", "date": "20261207", "fields": ["單位名稱", "買進金額", "賣出金額", "買賣差額"],
        "data": [
            ["自營商(自行買賣)", "500,000,000", "600,000,000", "-100,000,000"],
            ["自營商(避險)", "200,000,000", "600,000,000", "-400,000,000"],
            ["投信", "1,000,000,000", "800,000,000", "200,000,000"],
            ["外資及陸資(不含外資自營商)", "10,000,000,000", "9,000,000,000", "1,000,000,000"],
            ["外資自營商", "100", "0", "100"],
            ["合計", "", "", "700,000,000"],
        ],
    }
    flow = parse_twse_bfi82u(payload)
    assert flow.trade_date == "2026-12-07"
    assert (flow.foreign_net_bn, flow.trust_net_bn, flow.dealer_net_bn, flow.total_net_bn) == (10, 2, -5, 7)


def test_mi_margn_uses_official_totals_and_converts_units():
    fields = ["項目", "買進", "賣出", "現金(券)償還", "前日餘額", "今日餘額"]
    result = parse_twse_mi_margn({
        "stat": "OK", "date": "20261207", "tables": [{
            "fields": fields,
            "data": [
                ["融資(交易單位)", "0", "0", "0", "120,000", "130,000"],
                ["融券(交易單位)", "0", "0", "0", "5,000", "4,997"],
                ["融資金額(仟元)", "0", "0", "0", "320,000,000", "324,500,000"],
            ],
        }],
    })
    assert result.trade_date == "2026-12-07"
    assert result.margin_balance_bn == 3245
    assert result.margin_change_bn == 45
    assert result.short_balance_shares == 4_997_000
    assert result.short_change_shares == -3000


def test_taifex_uses_net_oi_for_foreign_tx_and_respects_cutoff():
    rows = [
        {"Date": "20261204", "ContractCode": "臺股期貨", "Item": "外資及陸資", "OpenInterest(Net)": "-42,000"},
        {"Date": "20261207", "ContractCode": "臺股期貨", "Item": "外資及陸資", "OpenInterest(Net)": "-40,000", "OpenInterest(Long)": "100,000"},
        {"Date": "20261207", "ContractCode": "小型臺指期貨", "Item": "外資及陸資", "OpenInterest(Net)": "999"},
        {"Date": "20261207", "ContractCode": "臺股期貨", "Item": "投信", "OpenInterest(Net)": "999"},
        {"Date": "20261208", "ContractCode": "臺股期貨", "Item": "外資及陸資", "OpenInterest(Net)": "999"},
    ]
    futures = parse_taifex_foreign_tx(rows, "2026-12-07")
    assert futures.trade_date == "2026-12-07"
    assert futures.foreign_tx_net_oi == -40_000
    assert futures.foreign_tx_oi_change == 2000


def test_mops_filters_tracklist_and_trims_official_subject_header():
    rows = [
        {"公司代號": "2330", "公司名稱": "台積電", "主旨 ": "法說會時程", "發言日期": "1151207"},
        {"公司代號": "2454", "公司名稱": "聯發科", "主旨 ": "法說會異動", "發言日期": "1151207"},
        {"公司代號": "2330", "公司名稱": "台積電", "主旨 ": "無日期的公告"},
    ]
    announcements = parse_mops_announcements(rows + rows[:1], {"2330"})
    assert [(a.code, a.subject, a.date_tst) for a in announcements] == [("2330", "法說會時程", "2026-12-07")]


@pytest.mark.parametrize("payload", [None, [], "invalid", {"stat": "很抱歉，沒有符合條件的資料!"}, [{"Date": "bad"}]])
def test_empty_and_malformed_endpoints_do_not_create_data(payload):
    assert not parse_twse_stock_day_all(payload)
    assert parse_twse_bfi82u(payload).total_net_bn is None
    assert parse_twse_mi_margn(payload).margin_balance_bn is None
    assert parse_taifex_foreign_tx(payload).foreign_tx_net_oi is None
    assert not parse_mops_announcements(payload, {"2330"})


def test_chips_history_rolling_cap_signed_streak_and_same_date_replacement(tmp_path):
    path = tmp_path / "history.json"
    day = date(2026, 10, 2)
    days = []
    for index in range(23):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        trade_date = day.isoformat()
        days.append(trade_date)
        inst = TWInstitutionalFlow(
            trade_date=trade_date, foreign_net_bn=10 if index < 21 else -5, trust_net_bn=-3,
        )
        update_chips_history(inst, TWMarginSnapshot(), TWFuturesSnapshot(), path=path)
        day += timedelta(days=1)
    assert inst.foreign_streak_days == -2
    assert inst.trust_streak_days <= -20
    assert list(load_chips_history(path)) == days[-20:]
    result = update_chips_history(inst, TWMarginSnapshot(), TWFuturesSnapshot(), path=path)
    assert len(result) == 20
    assert inst.foreign_streak_days == -2
    assert list(tmp_path.iterdir()) == [path]


def test_tw_anomaly_thresholds_and_missing_values():
    snapshot = MarketSnapshot(captured_at_tst="2026-12-07 15:20")
    assert detect_anomaly_flags(snapshot, {}) == ([], 12, "L0")
    snapshot.tw_market.institutional.total_net_bn = -30
    snapshot.tw_market.futures.foreign_tx_net_oi = -40_000
    flags, tsi, light = detect_anomaly_flags(snapshot, {})
    assert flags == ["FOREIGN_FUTURES_NET_SHORT_WARN", "TW_INSTITUTIONAL_HEAVY_SELL"]
    assert (tsi, light) == (34, "L1")


def test_missing_official_quotes_fall_back_without_fabricating_chips(monkeypatch):
    from src.collectors import market_data

    original_client = httpx.Client

    def reply(request):
        if request.url.path.endswith("STOCK_DAY_ALL"):
            return httpx.Response(503)
        return httpx.Response(200, json=[])

    def client(**kwargs):
        assert kwargs["trust_env"] == tw_market_data.get_http_trust_env()
        return original_client(transport=httpx.MockTransport(reply), **kwargs)

    def quotes(tickers, end_date):
        assert "2330.TW" in tickers
        return {"2330.TW": {"close": 1050.0, "as_of_date": end_date}}

    monkeypatch.setattr(tw_market_data.httpx, "Client", client)
    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", quotes)
    monkeypatch.setattr(tw_market_data, "load_chips_history", lambda: {})
    snapshot = tw_market_data.collect_tw_market_snapshot(load_settings(), "2026-12-07", persist_history=False)
    assert snapshot.ai_supply_chain["2330.TW"].source == "yfinance"
    assert snapshot.ai_supply_chain["2330.TW"].close == 1050
    assert snapshot.ai_supply_chain["3711.TW"].close is None
    assert snapshot.institutional.total_net_bn is None
    assert snapshot.futures.foreign_tx_net_oi is None
    assert any("STOCK_DAY_ALL" in gap and "503" in gap for gap in snapshot.data_gaps)


@pytest.mark.parametrize("fallback_date", ["2026-12-11", "2026-12-10"])
def test_tw_market_stale_gaps_follow_resolved_data(monkeypatch, caplog, fallback_date):
    from src.collectors import market_data

    client = httpx.Client
    trade_date = "2026-12-11"
    stale_date = "2026-12-10"
    settings = load_settings()
    tpex_ticks = [
        item["ticker"] for group in ("tw_ai_supply_chain", "tw_core_etfs")
        for item in settings.watchlist[group] if item["ticker"].endswith(".TWO")
    ]
    routes = {
        "exchangeReport/FMTQIK": [{"Date": stale_date, "TAIEX": "36000", "TradeValue": "600000000000"}],
        "afterTrading/FMTQIK": [{"Date": fallback_date, "TAIEX": "36814.39", "TradeValue": "619679000000"}],
        "STOCK_DAY_ALL": [{"Date": stale_date, "Code": "2330", "ClosingPrice": "1050"}],
        "BFI82U": {"date": trade_date, "data": [["合計", "", "", "-70754000000"]]},
        "marginTrading/MI_MARGN": {"date": trade_date, "data": [
            {"項目": "融資金額(仟元)", "前日餘額": "320000000", "今日餘額": "324500000"},
        ]},
        "tpex_mainboard_quotes": [
            {"Date": trade_date, "SecuritiesCompanyCode": ticker.split(".")[0], "Close": "50"}
            for ticker in tpex_ticks
        ],
        "tpex_3insti_daily_trading": [{"Date": trade_date, "Code": "3131", "TotalDifference": "100"}],
        "tpex_index": [{"Date": stale_date, "Close": "290"}],
        "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate": [
            {"Date": stale_date, "ContractCode": "TX", "Item": "外資", "OpenInterest(Net)": "-96000"},
        ],
    }

    def reply(request):
        if request.method == "POST":
            csv = f"Date,ContractCode,Item,OpenInterest(Net)\n2026-12-09,TX,外資,-96000\n{fallback_date},TX,外資,-96653"
            return httpx.Response(200, content=csv.encode())
        for suffix, payload in routes.items():
            if request.url.path.endswith(f"/{suffix}"):
                return httpx.Response(200, json=payload)
        return httpx.Response(200, json=[{"Date": trade_date}])

    def quotes(tickers, end_date):
        assert end_date == trade_date
        return {ticker: {"close": 50.0, "as_of_date": fallback_date} for ticker in tickers}

    monkeypatch.setattr(tw_market_data.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", quotes)
    monkeypatch.setattr(tw_market_data, "load_chips_history", lambda: {})
    with caplog.at_level("INFO", logger=tw_market_data.__name__):
        snapshot = tw_market_data.collect_tw_market_snapshot(settings, trade_date, persist_history=False)

    assert snapshot.taiex_index.as_of_date == snapshot.futures.trade_date == fallback_date
    endpoints = ("TWSE FMTQIK", "TAIFEX 外資台股期貨", "TWSE STOCK_DAY_ALL", "TPEx 櫃買指數")
    if fallback_date == trade_date:
        assert snapshot.data_gaps == []
        assert snapshot.taiex_turnover_bn == pytest.approx(6196.79)
        assert snapshot.futures.foreign_tx_net_oi == -96653
        assert snapshot.otc_index.source == snapshot.ai_supply_chain["2330.TW"].source == "yfinance"
        assert all(endpoint in caplog.text for endpoint in endpoints)
    else:
        assert all(f"{endpoint}：最新資料 {stale_date}" in snapshot.data_gaps for endpoint in endpoints)


def test_parse_twse_mi_index_quotes_handles_signed_html():
    payload = {
        "stat": "OK",
        "date": "20261214",
        "tables": [
            {
                "fields": ["證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差"],
                "data": [
                    ["2330", "台積電", "2,050.00", "<p style= color:red>+</p>", "40.00"],
                    ["2317", "鴻海", "209.00", "<p style= color:green>-</p>", "3.00"],
                    ["0050", "元大台灣50", "87.05", " ", "0.00"],
                    ["2454", "聯發科", "1,385.00", "X", "0.00"],
                ],
            }
        ],
    }
    quotes = tw_market_data.parse_twse_mi_index_quotes(payload)
    assert quotes["2330.TW"].close == pytest.approx(2050.0)
    assert quotes["2330.TW"].change == pytest.approx(40.0)
    assert quotes["2330.TW"].as_of_date == "2026-12-14"
    assert quotes["2317.TW"].change == pytest.approx(-3.0)
    assert quotes["0050.TW"].change == pytest.approx(0.0)
    assert quotes["2454.TW"].change is None


def test_stale_stock_day_all_falls_back_to_twse_mi_index(monkeypatch):
    from src.collectors import market_data

    original_client = httpx.Client
    trade_date = "2026-12-14"
    stale_date = "2026-12-11"
    mi_payload = {
        "stat": "OK",
        "date": "20261214",
        "tables": [
            {
                "fields": ["證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差"],
                "data": [["2330", "台積電", "2,050.00", "<p style= color:red>+</p>", "40.00"]],
            }
        ],
    }

    def reply(request):
        if request.url.path.endswith("/STOCK_DAY_ALL"):
            return httpx.Response(200, json=[{"Date": stale_date, "Code": "2330", "ClosingPrice": "2010"}])
        if request.url.path.endswith("/afterTrading/MI_INDEX"):
            return httpx.Response(200, json=mi_payload)
        return httpx.Response(200, json=[])

    monkeypatch.setattr(tw_market_data.httpx, "Client", lambda **kwargs: original_client(transport=httpx.MockTransport(reply), **kwargs))
    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", lambda tickers, end_date: {})
    monkeypatch.setattr(tw_market_data, "load_chips_history", lambda: {})
    snapshot = tw_market_data.collect_tw_market_snapshot(load_settings(), trade_date, persist_history=False)
    assert snapshot.ai_supply_chain["2330.TW"].source == "TWSE"
    assert snapshot.ai_supply_chain["2330.TW"].close == pytest.approx(2050.0)
    assert snapshot.ai_supply_chain["2330.TW"].as_of_date == trade_date
