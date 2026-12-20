import re
from datetime import date

import httpx
import pytest

from src.agents.daily_team import run_rule_based_daily_team
from src.agents.premarket_team import run_mock_premarket_team
from src.calculators.market_metrics import detect_anomaly_flags
from src.calculators.premarket_checklist import STEP3_UNAVAILABLE_VALUE, build_premarket_checklist
from src.collectors import market_data, tw_market_data as tw
from src.config_loader import load_settings
from src.publishers.markdown_renderer import render_postmarket_markdown, render_premarket_markdown
from src.schemas.market import MarketSnapshot, RunMetadata
from src.schemas.reports import DailyReportSchema


@pytest.fixture
def snapshot():
    return market_data.build_mock_snapshot(load_settings(), "2026-12-07")


def checklist(snapshot, level="L1"):
    return build_premarket_checklist(snapshot, DailyReportSchema.model_construct(alert_level=level))


def set_us(snapshot, values):
    quotes = [snapshot.us_indices[k] for k in ("^GSPC", "^IXIC", "^SOX")] + [snapshot.us_tech_bellwethers["TSM"]]
    for q, value in zip(quotes, values, strict=True):
        q.change_pct = value


@pytest.mark.parametrize(("values", "expected"), [
    ([.149] * 4, "中性"), ([.15] * 4, "紅"), ([-.15] * 4, "黑"), ([-.149] * 4, "中性"),
    ([1, 1, -1, -1], "中性"), ([1, 1, 1, -4], "中性"), ([.3, .3, 0, 0], "紅"),
    ([-.3, -.3, 0, 0], "黑"),
])
def test_us_directions(snapshot, values, expected):
    set_us(snapshot, values)
    steps = checklist(snapshot).steps
    assert [step.step_no for step in steps] == [1, 2, 3, 4]
    assert steps[0].direction == expected
    assert (steps[2].direction, steps[2].value_text) == ("不可得", STEP3_UNAVAILABLE_VALUE)


@pytest.mark.parametrize(("close", "pct", "flag", "expected", "above"), [
    (19.99, None, "", "紅", False), (19.5, 12, "", "中性", False), (20, 0, "", "中性", False),
    (20.01, 0, "", "黑", True), (None, 0, "", "不可評估", None), (19, 0, "DATA_MISSING", "不可評估", None),
])
def test_vix(snapshot, close, pct, flag, expected, above):
    q = snapshot.macro_indicators["^VIX"]
    q.close, q.change_pct, q.flag = close, pct, flag
    step = checklist(snapshot).steps[1]
    assert (step.direction, step.vix_above_20) == (expected, above)
    assert ">20：" + {True: "是", False: "否", None: "不可評估"}[above] in step.value_text


@pytest.mark.parametrize(("pct", "direction"), [(.1, "紅"), (.099, "中性"), (-.099, "中性"), (-.1, "黑")])
def test_night_deadband(snapshot, pct, direction):
    snapshot.tw_market.tx_night.change_pct = pct
    assert checklist(snapshot).steps[3].direction == direction


def test_missing_steps_and_old_cache(snapshot):
    data = snapshot.model_dump()
    del data["tw_market"]["tx_night"]
    del data["tw_market"]["tx_night_unavailable_reason"]
    old = MarketSnapshot.model_validate(data)
    result = checklist(old)
    assert result.steps[0].direction == result.steps[1].direction == "紅"
    assert "本次市場快照未取得" in result.steps[3].interpretation
    old.tw_market.tx_night_unavailable_reason = "交易所無同日行情"
    del old.us_indices["^SOX"]
    del old.macro_indicators["^VIX"]
    result = checklist(old)
    assert result.overall_bias == "不可評估"
    assert "^SOX" in result.steps[0].interpretation
    assert "缺資料" in result.steps[0].value_text
    assert "交易所無同日行情" in result.steps[3].interpretation


@pytest.mark.parametrize(("level", "move", "vix", "bias"), [
    ("L2", 1, 18, "偏紅"), ("L3", 1, 18, "偏紅"), ("L0", -1, 18, "偏黑"),
    ("L1", -1, 18, "偏黑"), ("L0", 1, 21, "分歧"),
])
def test_contradictions(snapshot, level, move, vix, bias):
    set_us(snapshot, [move] * 4)
    snapshot.macro_indicators["^VIX"].close = vix
    baseline = detect_anomaly_flags(snapshot, {})
    snapshot.tw_market.tx_night.change_pct = move
    result = checklist(snapshot, level)
    assert result.overall_bias == bias and result.tsi_contradiction
    assert "兩者口徑分歧不予調和" in result.summary_interpretation
    if move < 0:
        assert "美股隔夜收黑、台指期夜盤收黑" in result.summary_interpretation
    if vix > 20:
        assert "VIX 站上 20" in result.summary_interpretation
    assert detect_anomaly_flags(snapshot, {}) == baseline


def test_render_placement(snapshot):
    meta = RunMetadata(run_id="test", trade_date_tst="2026-12-07", generated_at_tst=snapshot.captured_at_tst)
    linkage, report = run_mock_premarket_team(meta, snapshot, [])
    args = (meta, snapshot, linkage, report, [])
    body = render_premarket_markdown(*args)
    title = "## 開盤前四步檢查表"
    assert body.index("管線階段") < body.index(title) < body.index("## 一、30 秒核心摘要")
    section = body.split(title)[1].split("## 一、30 秒核心摘要")[0]
    assert not re.search(r"領軍|隨費半走強|\bN\d{3}\b", section)
    snapshot.data_status = "UNASSESSABLE"
    assert title not in render_premarket_markdown(*args)
    settings = load_settings()
    meta.mode = "postmarket"
    post = market_data.build_mock_snapshot(settings, meta.trade_date_tst, "postmarket")
    assert post.tw_market.tx_night is None
    outputs = run_rule_based_daily_team(settings, meta, post, [])
    assert title not in render_postmarket_markdown(
        meta, post, outputs.us_linkage, outputs.tw_chips, outputs.supply_chain, outputs.report,
        outputs.strategy_output, [],
    )


def mis(day="20261218", clock="045959", symbol="TXFA7-M"):
    row = dict(SymbolID=symbol, CDate=day, CTime=clock, CLastPrice="23320", CRefPrice="23180",
               CTotalVolume="35406", Status="TC")
    return {"RtCode": "0", "RtData": {"QuoteList": [
        {**row, "SymbolID": "TXF-P"}, {**row, "SymbolID": "TXFA7/B7-M"}, row, {**row, "SymbolID": "TXFB7-M"},
    ]}}


def daily(day):
    return [{"Date": day, "Contract": "TX", "TradingSession": "盤後", "ContractMonth(Week)": "202701",
             "Last": "23320", "Change": "+140", "Volume": "35406"}]


def collect(responses):
    methods, sleeps = [], []

    def reply(request):
        methods.append(request.method)
        if request.method == "POST":
            assert request.headers["origin"] == "https://mis.taifex.com.tw"
        status, data = responses[len(methods) - 1]
        return httpx.Response(status, json=data)

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        result = tw.collect_tx_night_session("2026-12-21", "2026-12-18", client=client, sleep_fn=sleeps.append)
    return result, methods, sleeps


def test_retry_and_decade():
    (night, _, error), methods, sleeps = collect([(520, {}), (200, mis())])
    assert error and methods == ["POST", "POST"] and sleeps == [.5]
    assert (night.contract, night.quote_time_tst, night.change_pct) == ("TXFA7-M", "04:59:59", pytest.approx(140 / 23180 * 100))
    payload = mis("20291228", symbol="TXFA0-M")
    assert tw.parse_taifex_mis_tx_night(payload, "2029-12-31", "2029-12-28")[0].contract == "TXFA0-M"
    assert tw.parse_taifex_mis_tx_night({**payload, "RtCode": "1"}, "2029-12-31", "2029-12-28")[0] is None


@pytest.mark.parametrize(("day", "clock"), [("20261221", "9:30"), ("20261221", ":"), ("20261221", ""), ("20261221", "150500"), ("20261222", "045959")])
def test_lock_falls_back(day, clock):
    (night, reason, error), methods, sleeps = collect([(200, mis(day, clock)), (200, daily("20261221"))])
    assert (night.source, night.change, reason, error) == ("TAIFEX OpenAPI", 140, None, False)
    assert methods == ["POST", "GET"] and sleeps == []


@pytest.mark.parametrize("change", [-20, 20])
@pytest.mark.parametrize("source", ["MIS", "OpenAPI"])
def test_unrounded_night_direction(snapshot, source, change):
    close = 21000 + change
    if source == "MIS":
        payload = mis()
        for row in payload["RtData"]["QuoteList"]:
            row.update(CLastPrice=str(close), CRefPrice="21000")
        night, _ = tw.parse_taifex_mis_tx_night(payload, "2026-12-21", "2026-12-18")
    else:
        payload = daily("20261221")
        payload[0].update(Last=str(close), Change=str(change))
        night, _ = tw.parse_taifex_openapi_tx_night(payload, "2026-12-21")
    snapshot.tw_market.tx_night = night
    assert checklist(snapshot).steps[3].direction == "中性"


def test_exhausted_mis_rejects_stale_fallback(snapshot):
    (night, reason, error), methods, sleeps = collect([(520, {})] * 3 + [(200, daily("20261218"))])
    assert night is None and error and "指定交易日" in reason
    assert methods == ["POST"] * 3 + ["GET"] and sleeps == [.5, 1.]
    snapshot.data_gaps.append(f"TAIFEX 台指期夜盤：{reason}")
    sessions = (date(2026, 12, 4), date(2026, 12, 3))
    market_data._assess_market_snapshot(snapshot, {}, sessions, sessions)
    assert snapshot.data_status == "DEGRADED"


def test_optional_collection_isolated_from_chips(monkeypatch, tmp_path):
    settings = load_settings()
    target, previous = "2026-12-21", "2026-12-18"
    factory = httpx.Client
    paths = []

    def reply(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/getQuoteList"):
            return httpx.Response(200, json=mis("20261221"))
        if request.url.path.endswith("/BFI82U"):
            return httpx.Response(200, json={"date": previous, "data": [["合計", "", "", "-70754000000"]]})
        return httpx.Response(200, json=[])

    monkeypatch.setattr(tw.httpx, "Client", lambda **kw: factory(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", lambda *args, **kw: {})
    history_path = tmp_path / "history.json"
    update = tw.update_chips_history
    monkeypatch.setattr(tw, "update_chips_history", lambda *args, **kw: update(*args, path=history_path, **kw))
    plain = tw.collect_tw_market_snapshot(settings, previous)
    assert not any(path.endswith(("/getQuoteList", "/DailyMarketReportFut")) for path in paths)
    history = history_path.read_bytes()
    with_night = tw.collect_tw_market_snapshot(settings, previous, night_trade_date_tst=target)
    assert with_night.tx_night.as_of_date == target
    assert plain.as_of_date == with_night.as_of_date == previous
    assert history_path.read_bytes() == history

    monkeypatch.setattr(tw, "collect_tx_night_session", lambda *args, **kw: (None, "指定日期無資料", False))
    missing = tw.collect_tw_market_snapshot(settings, previous, night_trade_date_tst=target)
    assert missing.tx_night is None and missing.tx_night_unavailable_reason == "指定日期無資料"
    assert "TAIFEX 台指期夜盤：指定日期無資料" in missing.data_gaps
