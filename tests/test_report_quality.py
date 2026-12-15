import json
import re
from dataclasses import replace

import pytest

from src.agents import daily_team
from src.collectors.market_data import build_mock_snapshot
from src.collectors.news_rss import build_mock_news
from src.config_loader import load_settings
from src.publishers import markdown_renderer
from src.schemas.market import QuoteSnapshot, RunMetadata
from src.schemas.reports import KeyUSMover

DAY = "2026-12-15"
CORE_TICKERS = ("^GSPC", "^IXIC", "^SOX", "TSM", "NVDA", "AVGO", "NQ=F", "^TNX", "^VIX", "TWD=X", "^TWII")
QUOTE_BUCKETS = ("us_indices", "macro_indicators", "us_tech_bellwethers", "tw_benchmarks")


def _render(meta, snapshot, outputs, news):
    if meta.mode == "postmarket":
        return markdown_renderer.render_postmarket_markdown(
            meta, snapshot, outputs.us_linkage, outputs.tw_chips, outputs.supply_chain,
            outputs.report, outputs.strategy_output, news,
        )
    return markdown_renderer.render_premarket_markdown(
        meta, snapshot, outputs.us_linkage, outputs.report, news,
        outputs.tw_chips, outputs.supply_chain, outputs.strategy_output,
    )


@pytest.fixture(params=["premarket", "postmarket"])
def report_setup(request):
    mode = request.param
    settings = load_settings()
    meta = RunMetadata(run_id="report-quality", mode=mode, trade_date_tst=DAY, generated_at_tst=DAY, is_mock=True)
    snapshot = build_mock_snapshot(settings, DAY, mode)
    news = build_mock_news(DAY)
    outputs = daily_team.run_rule_based_daily_team(settings, meta, snapshot, news)
    return settings, meta, snapshot, outputs, news


@pytest.mark.parametrize("balance,change,expected_balance,expected_change", [
    (152500, -2390, "152.5", "-2.4"),
    (152000, 2000, "152", "+2"),
])
def test_chips_lot_units_and_streaks(balance, change, expected_balance, expected_change):
    snapshot = build_mock_snapshot(load_settings(), DAY)
    tw = snapshot.tw_market
    tw.margin.short_balance_shares = balance
    tw.margin.short_change_shares = change
    tw.institutional.foreign_net_bn = 1
    tw.institutional.trust_net_bn = -3
    tw.institutional.foreign_streak_days = 1
    tw.institutional.trust_streak_days = -2
    tw.futures.foreign_tx_net_oi = -28000
    tw.futures.foreign_tx_oi_change = 315
    payload = json.loads(daily_team._build_compact_snapshot_json(snapshot))["tw_market"]
    assert payload["margin"]["short_balance_lots"] == balance / 1000
    assert payload["margin"]["short_change_lots"] == change / 1000
    assert payload["margin"]["short_unit"] == "張"
    assert "short_balance_shares" not in payload["margin"]
    assert "short_change_shares" not in payload["margin"]
    assert tw.margin.short_balance_shares == balance
    assert payload["institutional"]["foreign_streak"] == "連買 1 個交易日"
    assert payload["institutional"]["trust_streak"] == "連賣 2 個交易日"
    assert not any(key.endswith("_streak_days") for key in payload["institutional"])
    label = "+315（淨空單減少 315 口）"
    assert payload["futures"]["foreign_tx_oi_change_label"] == label

    chips = daily_team._chips_research(snapshot)
    assert f"融券增減 {expected_change} 張" in chips.margin_retail_sentiment
    assert label in chips.futures_oi_assessment
    chips.institutional_summary = "投信連賣 - 2 日，外資連買−1 日，自營商 -5 億元。"
    rendered = markdown_renderer._render_chips(snapshot, chips, "籌碼")
    assert f"| 上市融券餘額（張） | {expected_balance} |" in rendered
    assert f"| {expected_change} |" in rendered
    assert "連買 1 個交易日" in rendered and "連賣 2 個交易日" in rendered
    assert "投信連賣 2 日，外資連買 1 日，自營商 -5 億元。" in rendered
    assert label in rendered


@pytest.mark.parametrize("net_oi,change,label", [
    (None, None, "N/A"),
    (None, -1200, "-1,200 口"),
    (None, 0, "0（持平）"),
    (-28000, 315, "+315（淨空單減少 315 口）"),
    (-28000, -315, "-315（淨空單增加 315 口）"),
    (25000, 315, "+315（淨多單增加 315 口）"),
    (25000, -315, "-315（淨多單減少 315 口）"),
    (20, 30, "+30（由淨空轉淨多）"),
    (-20, -30, "-30（由淨多轉淨空）"),
    (0, 25, "+25（淨空單歸零）"),
    (0, -25, "-25（淨多單歸零）"),
    (25, 25, "+25（淨多單增加 25 口）"),
    (-25, -25, "-25（淨空單增加 25 口）"),
])
def test_futures_change_direction(net_oi, change, label):
    assert markdown_renderer.format_futures_oi_change(net_oi, change) == label


def test_authoritative_snapshot_includes_every_quote(report_setup):
    settings, meta, snapshot, outputs, news = report_setup
    for group in QUOTE_BUCKETS:
        quotes = getattr(snapshot, group)
        for item in settings.watchlist[group]:
            ticker = item["ticker"]
            quotes.setdefault(ticker, QuoteSnapshot(ticker=ticker, name=item["name"], close=10.25, change_pct=0.5))
    snapshot.macro_indicators["RATE"] = QuoteSnapshot(ticker="RATE", name="Rate", close=2.0, change=0.125, unit="pct")
    snapshot.macro_indicators["RATE-REL"] = QuoteSnapshot(
        ticker="RATE-REL", name="Rate without absolute change", close=2.0, change_pct=-0.5, unit="pct",
    )
    # Duplicates from different buckets should render only once.
    snapshot.tw_benchmarks["META"] = snapshot.us_tech_bellwethers["META"]
    payload = json.loads(daily_team._build_compact_snapshot_json(snapshot))
    output = _render(meta, snapshot, outputs, news)
    section = output.split("（唯一權威數值表）", 1)[1].split("\n## ", 1)[0]
    tickers = re.findall(r"\| [^\n]+\(`([^`]+)`\) \|", section)
    assert tuple(tickers[:11]) == CORE_TICKERS
    assert len(tickers) == len(set(tickers))
    assert set(tickers) == set().union(*(payload[group] for group in QUOTE_BUCKETS))
    assert "(`DX-Y.NYB`) | 105.82 |" in section
    assert "(`META`) | 10.25 USD |" in section
    assert "(`JPY=X`) | 153.200 |" in section
    assert "(`RATE`) | 2.00% | +12.5 bps |" in section
    assert "(`RATE-REL`) | 2.00% | -0.50% |" in section
    assert ("台灣加權指數前收" in section) == (meta.mode == "premarket")


def test_source_index_combines_body_and_structured_citations(report_setup):
    _, meta, snapshot, outputs, news = report_setup
    outputs.report.macro_calendar_watch = []
    outputs.report.one_line_tw_opening_bias = "根據N003觀察市場。N003 重複引用。N999 無對應來源；XN002 並非引用。"
    outputs.us_linkage.key_us_movers = [
        KeyUSMover(ticker="NVDA", driver="AI", tw_linked_group="供應鏈", source_ids=["N001"]),
    ]
    extra = news[2].model_copy(update={"title": "標題內另有 N002"})
    bundle = [extra, news[1], news[0]]
    output = _render(meta, snapshot, outputs, bundle)
    index = output.rsplit("## 資料來源" if meta.mode == "postmarket" else "## 六、資料來源索引", 1)[1]
    assert re.findall(r"\[(N\d{3})\]", index) == ["N001", "N003"]
    assert news[1].url not in index


def test_source_index_empty_notice_when_body_omits_rss_citations(report_setup):
    _, meta, snapshot, outputs, news = report_setup
    outputs.report.macro_calendar_watch = []
    outputs.report.cited_source_ids = ["N001"]
    output = _render(meta, snapshot, outputs, news)
    assert "本次報告正文未直接引用外部 RSS 新聞條目。" in output
    assert all(item.url not in output for item in news)
