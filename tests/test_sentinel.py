"""市场动荡哨兵的离线精度矩阵与发布闭环。"""

import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
from google.adk.models import LlmResponse
from google.genai import types
from google.genai._transformers import t_schema

from src import main
from src.agents import sentinel_team
from src.calculators import sentinel_state
from src.calculators.sentinel_filter import (
    build_rule_based_sentinel_draft, compute_objective_d1_score, evaluate_sentinel_prefilter,
    finalize_sentinel_alert,
)
from src.calculators.sentinel_state import (
    evaluate_cooldown_and_cap, load_alerts_seen, merge_alerts_seen, record_pushed_alert, save_alerts_seen,
)
from src.collectors import market_data, news_rss
from src.collectors.news_rss import build_mock_sentinel_news, collect_rss_news
from src.config_loader import TAIPEI_TZ, load_settings
from src.publishers import archive_bundle, markdown_renderer, webhooks
from src.schemas.market import NewsItem, RunMetadata
from src.schemas.sentinel import AlertsSeenState, SentinelAssessmentDraft, TSIBreakdown

NOW = datetime(2026, 12, 27, 21, 15, tzinfo=TAIPEI_TZ)
DAY = NOW.date().isoformat()


@pytest.fixture
def settings():
    return load_settings()


@pytest.fixture
def meta():
    return RunMetadata(run_id="sentinel-test", mode="sentinel", trade_date_tst=DAY, generated_at_tst=f"{DAY} 21:15")


def _item(title, *, index=1, source="匿名論壇", tier=3):
    return NewsItem(
        source_id=f"N{index:03d}", title=title, url=f"https://example.com/news/{index}",
        source_name=source, tier=tier, published_at_tst=f"{DAY} 21:00",
    )


def _setup(settings, scenario):
    snapshot = market_data.build_mock_sentinel_snapshot(settings, DAY, scenario)
    news = build_mock_sentinel_news(DAY, scenario)
    prefilter = evaluate_sentinel_prefilter(snapshot, news, settings.thresholds)
    return snapshot, news, prefilter


@pytest.mark.parametrize("headline,source,moves,category", [
    ("Fed unexpected rate hike", "Federal Reserve", {"^TNX": 0.17, "^GSPC": -2.1, "^VIX": 22}, "貨幣總經"),
    ("美國正式公布全面半導體關稅", "White House", {"^SOX": -4.6, "TSM": -5.8, "NQ=F": -2.3}, "關稅管制"),
    ("BOJ surprise rate hike triggers carry trade unwind", "Bank of Japan",
     {"JPY=X": -2.5, "^VIX": 20, "^GSPC": -2}, "貨幣總經"),
    ("NVDA 資本支出大幅下修，CSP 展望暴雷", "Company Filing",
     {"^SOX": -4, "NQ=F": -3, "TSM": -4, "NVDA": -14}, "AI敘事反轉"),
    ("官方確認台海風險升級", "官方新聞稿", {"^TWII": -3.2, "TSM": -5, "^VIX": 21}, "地緣政治"),
    ("中東能源危機推升原油價格", "官方能源公告", {"CL=F": 8, "^VIX": 21, "^GSPC": -2}, "地緣政治"),
    ("Regional bank failure raises liquidity concerns", "Official regulator",
     {"^GSPC": -3, "^VIX": 30, "^TNX": -0.16}, "流動性危機"),
    ("CPI inflation surprise", "Bureau of Labor Statistics",
     {"^TNX": 0.16, "^GSPC": -2, "NQ=F": -3}, "貨幣總經"),
    ("出口禁令擴大至先進運算晶片", "官方商務公告", {"^SOX": -4.3, "TSM": -4.8, "^TWII": -2.8}, "關稅管制"),
    ("TSM guidance misses as company cuts outlook", "Company Filing",
     {"^SOX": -3.9, "TSM": -7, "^TWII": -2.5}, "AI敘事反轉"),
])
def test_historical_shock_matrix(settings, meta, headline, source, moves, category):
    snapshot, _, _ = _setup(settings, "calm")
    for bucket in (snapshot.us_indices, snapshot.us_tech_bellwethers, snapshot.macro_indicators, snapshot.tw_benchmarks):
        for ticker, move in moves.items():
            if ticker in bucket:
                bucket[ticker].change_pct = move
                if ticker == "^TNX":
                    bucket[ticker].change = move
    news = [_item(headline, source=source, tier=1)]
    prefilter = evaluate_sentinel_prefilter(snapshot, news, settings.thresholds)
    assert prefilter.triggered
    alert = sentinel_team.run_rule_based_sentinel(settings, meta, snapshot, news, prefilter)
    assert alert.category == category
    assert alert.alert_level in ("L3", "L4")
    assert alert.trigger_push_alert
    assert evaluate_cooldown_and_cap(alert, AlertsSeenState(), NOW, settings.thresholds).action == "PUSH"


@pytest.mark.parametrize("headline,triggered", [
    ("匿名爆料：據稱晶片關稅升級並引發砍單", True),
    ("匿名論壇：聯準會緊急降息、通膨消息未證實", True),
    ("匿名轉傳：台海地緣警訊待查證", True),
    ("匿名爆料：伺服器砍單", False),
    ("匿名論壇猜測銀行緊急救援", False),
    ("匿名轉傳：舊聞把出口管制變成新禁令", True),
    ("匿名爆料：Fed 可能改變想法", False),
    ("匿名自媒體：AI 股恐全面暴雷", False),
    ("匿名爆料：CPI inflation 升溫", True),
    ("匿名轉載：中國關稅傳聞", False),
])
def test_headline_rumor_matrix(settings, meta, headline, triggered):
    snapshot, _, _ = _setup(settings, "calm")
    news = [_item(headline)]
    prefilter = evaluate_sentinel_prefilter(snapshot, news, settings.thresholds)
    assert prefilter.triggered == triggered
    alert = sentinel_team.run_rule_based_sentinel(settings, meta, snapshot, news, prefilter)
    assert alert.tsi_score <= 49 and not alert.trigger_push_alert
    if triggered:
        assert alert.is_rumor_capped and alert.headline.startswith("[市場傳聞-待查證]")


@pytest.mark.parametrize("ticker,group,field,value,expected", [
    ("^SOX", "us_indices", "change_pct", -2, 5),
    ("^SOX", "us_indices", "change_pct", 3, 10),
    ("^SOX", "us_indices", "change_pct", -4, 14),
    ("^GSPC", "us_indices", "change_pct", -1, 3),
    ("^GSPC", "us_indices", "change_pct", 1.5, 7),
    ("^GSPC", "us_indices", "change_pct", 2, 10),
    ("^VIX", "macro_indicators", "close", 25, 10),
    ("^VIX", "macro_indicators", "close", 30, 14),
    ("^VIX", "macro_indicators", "change_pct", -20, 0),
    ("^VIX", "macro_indicators", "change_pct", 15, 7),
    ("^VIX", "macro_indicators", "change_pct", 20, 10),
    ("^TNX", "macro_indicators", "change", -0.10, 6),
    ("^TNX", "macro_indicators", "change", 0.15, 8),
    ("JPY=X", "macro_indicators", "change_pct", -1.5, 6),
    ("JPY=X", "macro_indicators", "change_pct", -2.0, 8),
    ("TSM", "us_tech_bellwethers", "change_pct", -3.5, 6),
    ("TSM", "us_tech_bellwethers", "change_pct", -4, 8),
    ("CL=F", "macro_indicators", "change_pct", 5, 8),
    ("NQ=F", "macro_indicators", "change_pct", -2, 7),
    ("^TWII", "tw_benchmarks", "change_pct", 2, 6),
])
def test_objective_d1_prices(settings, ticker, group, field, value, expected):
    snapshot, _, _ = _setup(settings, "calm")
    setattr(getattr(snapshot, group)[ticker], field, value)
    score, flags = compute_objective_d1_score(snapshot, settings.thresholds)
    assert score == expected
    if ticker in ("CL=F", "NQ=F", "^TWII"):
        assert flags == [f"{ticker}_MOVE"]


def test_prefilter_counts_distinct_sources_and_not_repeated_words(settings):
    snapshot, _, _ = _setup(settings, "calm")
    keyword = "tariff tariff"
    local = _item(keyword, source="CNA")
    secondary = _item("tariff follows review", index=2, source="Country News")
    assert evaluate_sentinel_prefilter(snapshot, [local, secondary], settings.thresholds).triggered
    duplicate = secondary.model_copy(update={"source_name": "cna"})
    assert not evaluate_sentinel_prefilter(snapshot, [local, duplicate], settings.thresholds).triggered
    false_match = _item("cpiindex", tier=1)
    assert not evaluate_sentinel_prefilter(snapshot, [false_match], settings.thresholds).triggered


def _inflated_draft(settings, snapshot, news, prefilter):
    draft = build_rule_based_sentinel_draft(snapshot, news, settings.thresholds, prefilter)
    return draft.model_copy(update={
        "tsi_breakdown": TSIBreakdown(
            d1_market_pricing=28, d2_systemic_impact=25, d3_tw_ai_directness=20,
            d4_source_credibility=15, d5_surprise_factor=10,
        ),
        "verification_status": "官方公告",
        "cited_source_ids": ["N001", "N999", "N001", "invalid"],
        "headline": "保證獲利",
        "step2_us_tech_fx": "來源 N999",
        "watch_metrics_24h": ["立即買進"],
    })


def test_hard_caps_and_sanitizes_model_output(settings, meta):
    snapshot, news, prefilter = _setup(settings, "rumor")
    news[0].source_id = "N007"
    alert = finalize_sentinel_alert(
        _inflated_draft(settings, snapshot, news, prefilter), meta, snapshot, news, settings.thresholds,
    )
    assert alert.tsi_breakdown.d1_market_pricing == 5
    assert alert.tsi_breakdown.d4_source_credibility == 5
    assert alert.alert_level == "L2" and alert.tsi_score == 49 and not alert.trigger_push_alert
    assert alert.is_rumor_capped and alert.headline.startswith("[市場傳聞-待查證]")
    assert "保證獲利" not in alert.headline and "立即買進" not in alert.watch_metrics_24h
    assert "N999" not in alert.step2_us_tech_fx
    assert alert.cited_source_ids == []


@pytest.mark.parametrize("reported,source,expected,d4", [
    ("單一媒體報導", "匿名論壇", "市場傳聞-未證實", 5),
    ("多方權威確認", "White House", "多方權威確認", 12),
    ("單一媒體報導", "CNBC Markets", "單一媒體報導", 9),
    ("單一媒體報導", "White House", "單一媒體報導", 15),
])
def test_verification_status_only_moves_down(settings, meta, reported, source, expected, d4):
    snapshot, _, _ = _setup(settings, "calm")
    news = [
        _item("匿名爆料：晶片關稅消息未證實", source=source)
        if source == "匿名論壇" else _item("Semiconductor tariff announced", source=source, tier=1)
    ]
    prefilter = evaluate_sentinel_prefilter(snapshot, news, settings.thresholds)
    draft = _inflated_draft(settings, snapshot, news, prefilter).model_copy(update={
        "verification_status": reported,
    })
    alert = finalize_sentinel_alert(draft, meta, snapshot, news, settings.thresholds)
    assert alert.verification_status == expected
    assert alert.tsi_breakdown.d4_source_credibility == d4
    if d4 == 5:
        assert alert.headline.startswith("[市場傳聞-待查證]")
        assert alert.is_rumor_capped and not alert.trigger_push_alert


def test_adk_schema_compatibility():
    for schema in (SentinelAssessmentDraft, TSIBreakdown):
        assert t_schema(None, schema)
        schema_json = json.dumps(schema.model_json_schema())
        for keyword in ("exclusiveMinimum", "exclusiveMaximum", "additionalProperties"):
            assert keyword not in schema_json


@pytest.mark.parametrize("scenario,outcome,calls,level,tier", [
    ("calm", "ok", [], "L0", "rule"),
    ("rumor", "inflated", ["flash"], "L2", "flash"),
    ("l3", "ok", ["flash", "pro"], "L3", "pro"),
    ("l4", "ok", ["flash", "pro"], "L4", "pro"),
    ("l4", "pro-503", ["flash", "pro"], "L4", "flash"),
    ("l4", "pro-timeout", ["flash", "pro"], "L4", "flash"),
    ("l4", "flash-retry", ["flash", "flash", "pro"], "L4", "pro"),
    ("l4", "all-fail", ["flash", "flash"], "L4", "rule"),
])
def test_adk_attempts_with_offline_callbacks(monkeypatch, settings, meta, scenario, outcome, calls, level, tier):
    monkeypatch.delenv("SENTINEL_ENABLE_SEARCH_GROUNDING", raising=False)
    monkeypatch.setattr(sentinel_team, "PRO_TIMEOUT_SECONDS", 0.5)
    settings = replace(settings, gemini_api_key="offline-marker")
    snapshot, news, prefilter = _setup(settings, scenario)
    draft = (
        _inflated_draft(settings, snapshot, news, prefilter)
        if outcome == "inflated"
        else build_rule_based_sentinel_draft(snapshot, news, settings.thresholds, prefilter)
    )
    real_builder = sentinel_team.build_sentinel_agent
    seen = []
    models = []

    def build(*args, **kwargs):
        agent = real_builder(*args, **kwargs)
        stage = "pro" if kwargs["deep_mode"] else "flash"

        async def respond(callback_context, llm_request):
            seen.append(stage)
            models.append(kwargs["model_override"])
            if stage == "pro" and outcome == "pro-timeout":
                await asyncio.sleep(3)
            if outcome == "all-fail" or (stage == "pro" and outcome == "pro-503") or (
                outcome == "flash-retry" and len(seen) == 1
            ):
                raise RuntimeError("503 UNAVAILABLE")
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=draft.model_dump_json())]))

        agent.before_model_callback = respond
        return agent

    monkeypatch.setattr(sentinel_team, "build_sentinel_agent", build)
    alert = asyncio.run(sentinel_team.run_adk_sentinel(settings, meta, snapshot, news, prefilter))
    assert seen == calls
    assert alert.alert_level == level and alert.model_tier_used == tier
    assert meta.is_llm_degraded == (outcome == "all-fail")
    if outcome == "flash-retry":
        assert models[0] != models[1] and models[-1] == settings.pro_model


def test_grounding_is_a_separate_optional_agent(monkeypatch, settings):
    instances = []

    async def reply(agent, run_id, request):
        instances.append(agent)
        raise RuntimeError("Grounding unavailable")

    monkeypatch.setattr(sentinel_team, "_agent_output", reply)
    monkeypatch.delenv("SENTINEL_ENABLE_SEARCH_GROUNDING", raising=False)
    assert asyncio.run(sentinel_team._grounding(settings, "test", "[]", float("inf"))) == ""
    assert instances == []
    monkeypatch.setenv("SENTINEL_ENABLE_SEARCH_GROUNDING", "true")
    assert asyncio.run(sentinel_team._grounding(settings, "test", "[]", float("inf"))) == ""
    assert len(instances) == 1 and instances[0].tools and instances[0].output_schema is None


@pytest.fixture
def l3_alert(settings, meta):
    return sentinel_team.run_rule_based_sentinel(settings, meta, *_setup(settings, "l3"))


@pytest.mark.parametrize("elapsed,updates,expected", [
    (120, {}, "SUPPRESSED_COOLDOWN"),
    (241, {}, "PUSH"),
    (240, {}, "PUSH"),
    (60, {"alert_level": "L4", "tsi_score": 82}, "ESCALATED_PUSH"),
    (60, {"tsi_score": 77}, "ESCALATED_PUSH"),
    (60, {"verification_status": "官方公告"}, "ESCALATED_PUSH"),
    (60, {"verification_status": "多方權威確認"}, "ESCALATED_PUSH"),
])
def test_cooldown_and_three_escalations(settings, l3_alert, elapsed, updates, expected):
    baseline = l3_alert.model_copy(update={"tsi_score": 62, "verification_status": "單一媒體報導"})
    state = record_pushed_alert(AlertsSeenState(), baseline, "prior.md", NOW)
    decision = evaluate_cooldown_and_cap(
        baseline.model_copy(update=updates), state, NOW + timedelta(minutes=elapsed), settings.thresholds,
    )
    assert decision.action == expected
    assert decision.is_escalation == (expected == "ESCALATED_PUSH")


def test_state_order_force_cap_and_l4_exemption(settings, l3_alert):
    state = record_pushed_alert(AlertsSeenState(daily_push_counts={DAY: 4}), l3_alert, "prior.md", NOW)
    assert evaluate_cooldown_and_cap(l3_alert, state, NOW, settings.thresholds).action == "SUPPRESSED_DAILY_CAP"
    assert evaluate_cooldown_and_cap(l3_alert, state, NOW, settings.thresholds, force=True).action == "PUSH"
    low = l3_alert.model_copy(update={"tsi_score": 59})
    assert evaluate_cooldown_and_cap(low, state, NOW, settings.thresholds, force=True).action == "BELOW_THRESHOLD"
    high = l3_alert.model_copy(update={"alert_level": "L4", "tsi_score": 95, "event_fingerprint": f"{DAY}:other"})
    assert evaluate_cooldown_and_cap(high, state, NOW.astimezone(timezone.utc), settings.thresholds).action == "PUSH"


def test_state_merge_retention_atomic_write_and_corruption(tmp_path, l3_alert):
    path = tmp_path / "alerts_seen.json"
    old = record_pushed_alert(
        AlertsSeenState(), l3_alert.model_copy(update={"event_fingerprint": "old"}), "old.md", NOW - timedelta(days=8),
    )
    base = record_pushed_alert(old, l3_alert, "base.md", NOW)
    assert record_pushed_alert(base, l3_alert, "base.md", NOW) == base
    updated = record_pushed_alert(base, l3_alert, "new.md", NOW + timedelta(minutes=1))
    other = l3_alert.model_copy(update={"event_fingerprint": f"{DAY}:extra"})
    concurrent = record_pushed_alert(base, other, "extra.md", NOW + timedelta(minutes=1))
    merged = merge_alerts_seen(updated, concurrent, now=NOW)
    assert merged == merge_alerts_seen(concurrent, updated, now=NOW)
    assert set(merged.events) == {l3_alert.event_fingerprint, other.event_fingerprint}
    assert merged.events[l3_alert.event_fingerprint].last_report_path == "new.md"
    assert merged.events[l3_alert.event_fingerprint].push_count == 2
    assert merged.daily_push_counts == {DAY: 3}
    save_alerts_seen(merged, path, now=NOW)
    assert load_alerts_seen(path) == merged
    assert list(tmp_path.iterdir()) == [path]
    path.write_text("{", encoding="utf-8")
    assert load_alerts_seen(path) == AlertsSeenState()


def test_archive_merge_interprets_naive_now_as_taipei(l3_alert):
    class NaiveTaipeiClock(datetime):
        def astimezone(self, tz=None):
            pytest.fail("A naive Taipei timestamp must not use the host timezone")

    retained_at = NOW - timedelta(days=7)
    expired_at = retained_at - timedelta(seconds=1)
    expired_alert = l3_alert.model_copy(update={"event_fingerprint": f"{DAY}:expired"})
    state = record_pushed_alert(AlertsSeenState(), l3_alert, "recent.md", retained_at)
    state = record_pushed_alert(state, expired_alert, "expired.md", expired_at)
    state_data = state.model_dump(mode="json")
    naive_now = NaiveTaipeiClock(2026, 12, 27, 21, 15)
    result = archive_bundle.merge_alert_state_data({}, state_data, retention_days=7, now=naive_now)
    assert set(result["events"]) == {l3_alert.event_fingerprint}
    assert result == archive_bundle.merge_alert_state_data({}, state_data, retention_days=7, now=NOW)


@pytest.mark.parametrize("level,color", [("L3", 0xE67E22), ("L4", 0xE74C3C)])
def test_publication_format_and_limits(settings, meta, l3_alert, level, color):
    snapshot, news, _ = _setup(settings, "l3")
    alert = l3_alert.model_copy(update={
        "alert_level": level, "is_escalation_update": True, "step1_global": "🌐" * 8000,
        "headline": "主題" * 500, "verified_fact_summary": "摘要" * 4000,
    })
    url = "https://example.com/archived-report"
    payload = webhooks.build_sentinel_discord_payload(meta, snapshot, alert, url)
    embed = payload["embeds"][0]
    assert embed["color"] == color and embed["title"].startswith("【更新升級】")
    assert embed["url"] == url
    if level == "L4":
        assert payload["content"] == "@here 🔴 【極端系統性衝擊警報｜L4】"
    else:
        assert "content" not in payload
    text = webhooks.build_sentinel_telegram_message(meta, snapshot, alert, url)
    assert len(text.encode("utf-16-le")) // 2 <= 3900 and text.endswith(url)
    assert "D5 突發性與預期差" in text and "3. 台股傳導" in text
    markdown = markdown_renderer.render_sentinel_alert_markdown(meta, snapshot, alert, news)
    assert "風險應變與避險資產連動觀察" in markdown if level == "L4" else "風險應變與避險資產連動觀察" not in markdown
    assert "TSI 維度" in markdown and "原始權威來源" in markdown and "不構成投資建議" in markdown


@pytest.mark.parametrize("slug", ["../outside", "x/y", "x\\y", "UPPER", "", "-leading", "x" * 49])
def test_report_path_rejects_invalid_slug(slug):
    with pytest.raises(ValueError):
        markdown_renderer.alert_output_path(f"{DAY} 21:15", "L3", slug)


@pytest.mark.parametrize("scenario,expected", [
    ("calm", "0 LLM Token"), ("rumor", "BELOW_THRESHOLD"), ("l3", "L3"), ("l4", "L4"),
])
def test_cli_scenarios_never_write_when_dry_run(monkeypatch, tmp_path, caplog, scenario, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(sentinel_state, "ALERTS_SEEN_PATH", tmp_path / "state.json")

    async def unexpected(*args, **kwargs):
        pytest.fail("Mock scenario must not use ADK or webhooks")

    monkeypatch.setattr(main, "run_adk_sentinel", unexpected)
    monkeypatch.setattr(main, "_deliver_notification", unexpected)
    caplog.set_level("INFO")
    assert main.main(["--mode", "sentinel", "--mock", "--mock-scenario", scenario, "--dry-run"]) == 0
    assert expected in caplog.text
    assert not list(tmp_path.iterdir())


def test_cli_live_calm_does_not_access_adk_state_or_notify(monkeypatch, settings):
    snapshot, news, _ = _setup(settings, "calm")
    monkeypatch.setattr(main, "load_settings", lambda: replace(settings, gemini_api_key="offline-marker"))

    async def collect(*args):
        return snapshot, news

    def forbidden(*args, **kwargs):
        pytest.fail("A calm scan must stop before ADK, state, reports, or webhooks")

    monkeypatch.setattr(main, "_collect_sentinel_inputs", collect)
    for name in ("run_adk_sentinel", "load_alerts_seen", "save_sentinel_alert_markdown", "_deliver_notification"):
        monkeypatch.setattr(main, name, forbidden)
    assert main.main(["--mode", "sentinel"]) == 0


def test_sentinel_dual_collection_failure_warns_and_is_unassessable(monkeypatch, caplog, settings):
    def market_failed(*args, **kwargs):
        raise TimeoutError("market timeout")

    def rss_failed(*args, **kwargs):
        raise OSError("RSS unavailable")

    snapshot_class = main.MarketSnapshot

    def fallback_snapshot(**kwargs):
        assert kwargs["data_status"] == "UNASSESSABLE"
        return snapshot_class(**kwargs)

    def no_adk(*args, **kwargs):
        pytest.fail("Unavailable market and RSS data must not trigger ADK")

    monkeypatch.setattr(main, "collect_sentinel_snapshot", market_failed)
    monkeypatch.setattr(main, "collect_rss_news", rss_failed)
    monkeypatch.setattr(main, "MarketSnapshot", fallback_snapshot)
    monkeypatch.setattr(main, "now_taipei", lambda: NOW)
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "run_adk_sentinel", no_adk)
    assert main.main(["--mode", "sentinel"]) == 0
    warnings = {record.getMessage() for record in caplog.records if record.levelname == "WARNING"}
    assert "行情和 RSS 均不可用，结束本轮哨兵扫描" in warnings


@pytest.mark.parametrize("count", [1, 5])
def test_mock_dry_run_ignores_persisted_cooldown_and_cap(monkeypatch, tmp_path, caplog, l3_alert, count):
    state_path = tmp_path / "alerts_seen.json"
    state = record_pushed_alert(AlertsSeenState(daily_push_counts={DAY: count - 1}), l3_alert, "prior.md", NOW)
    save_alerts_seen(state, state_path, now=NOW)
    original = state_path.read_bytes()
    monkeypatch.setattr(sentinel_state, "ALERTS_SEEN_PATH", state_path)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main, "now_taipei", lambda: NOW)
    caplog.set_level("INFO")

    assert main.main(["--mode", "sentinel", "--mock", "--mock-scenario", "l3", "--dry-run"]) == 0
    assert "哨兵状态裁决 PUSH" in caplog.messages
    assert "哨兵预览已渲染" in caplog.text
    assert state_path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [state_path]


def test_archive_and_notify_only_end_to_end(monkeypatch, tmp_path, settings):
    scan = tmp_path / "scan"
    archive = tmp_path / "archive"
    scan.mkdir()
    archive.mkdir()
    monkeypatch.chdir(scan)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", scan / "reports")
    monkeypatch.setattr(sentinel_state, "ALERTS_SEEN_PATH", scan / archive_bundle.ALERT_STATE_PATH)
    monkeypatch.setattr(main, "PROJECT_ROOT", archive)
    timestamp = datetime.now(TAIPEI_TZ).replace(second=0, microsecond=0)
    monkeypatch.setattr(main, "now_taipei", lambda: timestamp)
    monkeypatch.setattr(main, "load_settings", lambda: replace(
        settings, github_repo_url="https://github.example/repo", discord_webhook_url="offline-discord",
        telegram_chat_id="offline-chat", telegram_bot_token="offline-telegram",
    ))
    snapshot, news, _ = _setup(settings, "l4")

    async def collect(*args):
        return snapshot, news

    monkeypatch.setattr(main, "_collect_sentinel_inputs", collect)
    sent = []

    def post(endpoint, payload, **kwargs):
        sent.append(payload)

    monkeypatch.setattr(webhooks, "_post_with_retry", post)
    bundle = scan / "bundle"
    meta_path = bundle / "notification.json"
    assert main.main(["--mode", "sentinel", "--skip-notify", "--notification-payload", str(meta_path)]) == 0
    assert not sent
    relative = archive_bundle.prepare_bundle(bundle)
    assert archive_bundle.SENTINEL_REPORT_PATH.fullmatch(relative.as_posix())
    scan_state = load_alerts_seen()
    assert scan_state.daily_push_counts == {timestamp.date().isoformat(): 1}

    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    unsafe = {**payload, "relative_report_path": "reports/alerts/../../outside.md"}
    meta_path.write_text(json.dumps(unsafe), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid sentinel report path"):
        archive_bundle.prepare_bundle(bundle)
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.chdir(archive)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", archive / "reports")
    applied = subprocess.run(
        [sys.executable, "-I", archive_bundle.__file__, "apply", str(bundle)],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    assert applied.stdout.strip() == relative.as_posix()
    assert load_alerts_seen(archive / archive_bundle.ALERT_STATE_PATH) == scan_state
    assert not (archive / archive_bundle.HISTORY_PATH).exists()

    # 目标分支已新增另一事件时，应用旧工件不能覆盖它或重复累计。
    alert = sentinel_team.run_rule_based_sentinel(
        settings,
        RunMetadata(
            run_id="other", mode="sentinel", trade_date_tst=timestamp.date().isoformat(),
            generated_at_tst=f"{timestamp:%Y-%m-%d %H:%M}",
        ),
        *_setup(settings, "l4"),
    )
    other = alert.model_copy(update={"event_fingerprint": f"{timestamp.date().isoformat()}:other"})
    state_path = archive / archive_bundle.ALERT_STATE_PATH
    save_alerts_seen(record_pushed_alert(AlertsSeenState(), other, "other.md", timestamp), state_path, now=timestamp)
    assert archive_bundle.apply_bundle(bundle) == relative
    assert len(load_alerts_seen(state_path).events) == 2
    assert load_alerts_seen(state_path).daily_push_counts == {timestamp.date().isoformat(): 2}

    argv = ["--notify-only", "--notification-payload", str(meta_path), "--report-commit-sha", "a" * 40]
    assert main.main(argv) == 0 and len(sent) == 2
    assert sent[0]["embeds"][0]["url"].endswith(f"/blob/{'a' * 40}/{relative.as_posix()}")
    assert (archive / "cache" / "notification-delivery" / f"sentinel-{timestamp:%Y-%m-%d}.sqlite3").exists()
    assert main.main(argv) == 0 and len(sent) == 2

    content = relative.read_text(encoding="utf-8")
    relative.write_text(content + "\nTampered", encoding="utf-8")
    assert main.main(argv) == 1 and len(sent) == 2


def test_lightweight_collector_only_requests_core_quotes(monkeypatch, settings):
    def batch(tickers, end_date, *, parallel):
        assert len(tickers) == 14 and parallel
        assert {"^SOX", "CL=F", "NQ=F", "^TWII", "2330.TW"} <= set(tickers)
        return {"^SOX": {"close": 101.0, "prev_close": 100.0, "change_pct": 1.0}}

    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", batch)
    snapshot = market_data.collect_sentinel_snapshot(settings)
    assert snapshot.us_indices["^SOX"].close == 101.0
    assert snapshot.data_status == "DEGRADED" and len(snapshot.data_gaps) == 13


def test_sentinel_rss_lookback_retains_independent_reports(monkeypatch, settings):
    def entry(title, url, hours):
        pubdate = format_datetime(NOW - timedelta(hours=hours))
        return f"<item><title>{title}</title><link>{url}</link><pubDate>{pubdate}</pubDate></item>"

    class FeedClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def get(self, url, timeout):
            first = entry("Semiconductor tariff increases", url + "/new", 2)
            old = entry("Inflation returns above consensus", url + "/old", 10)
            content = first + old if url.endswith("/a") else first
            response = type("FeedResponse", (), {
                "text": f"<rss version='2.0'><channel>{content}</channel></rss>",
                "raise_for_status": lambda self: None,
            })
            return response()

    settings = replace(settings, rss_sources={"feeds": [
        {"name": "Source A", "url": "https://example.com/a", "tier": 2},
        {"name": "Source B", "url": "https://example.com/b", "tier": 2},
    ]})
    monkeypatch.setattr(news_rss.httpx, "Client", FeedClient)
    recent = collect_rss_news(settings, cutoff=NOW, lookback_hours=6)
    assert recent.health.succeeded_feeds == 2
    assert {item.source_name for item in recent.news} == {"Source A", "Source B"}
    assert all(item.title == "Semiconductor tariff increases" for item in recent.news)
    regular = collect_rss_news(settings, cutoff=NOW)
    assert {item.title for item in regular.news} == {
        "Semiconductor tariff increases", "Inflation returns above consensus",
    }
