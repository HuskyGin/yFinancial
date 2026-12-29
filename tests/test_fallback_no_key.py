"""回归测试：验证 LLM 降级模式、数据完整性红线、代理开关与 AQ. Key 路由逻辑。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
from pathlib import Path

import pytest

import src.main as main_module
from src.agents.premarket_team import run_mock_premarket_team
from src.collectors.market_data import build_mock_snapshot
from src.collectors.news_rss import build_mock_news
from src.config_loader import TAIPEI_TZ, get_http_trust_env, load_settings
from src.publishers.markdown_renderer import LLM_DEGRADED_MARKER, is_degraded_report_file
from src.publishers.webhooks import build_discord_payload, build_telegram_message
from src.schemas.market import RunMetadata


def _patch_collectors(monkeypatch, *, bearish: bool = False):
    settings = load_settings()
    monkeypatch.setattr(main_module, "now_taipei", lambda: datetime(2026, 12, 7, 7, 20, tzinfo=TAIPEI_TZ))

    def _snapshot(s, mode="premarket"):
        snap = build_mock_snapshot(s, "2026-12-07")
        if bearish:
            snap.us_indices["^SOX"].change_pct = -4.29
            snap.us_tech_bellwethers["NVDA"].change_pct = -3.85
            snap.us_tech_bellwethers["TSM"].change_pct = -3.12
            snap.tsm_adr.adr_change_pct = -3.12
            snap.baseline_tsi_score = 52
            snap.baseline_alert_level = "L2"
        return snap

    monkeypatch.setattr(main_module, "collect_market_snapshot", _snapshot)
    monkeypatch.setattr(
        main_module,
        "collect_rss_news",
        lambda s: build_mock_news("2026-12-07"),
    )
    return settings


def test_no_api_key_produces_llm_degraded_brief_not_mock(tmp_path, monkeypatch):
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    _patch_collectors(monkeypatch, bearish=True)

    orig_load = main_module.load_settings

    def fake_load():
        s = orig_load()
        object.__setattr__(s, "gemini_api_key", "")
        object.__setattr__(s, "discord_webhook_url", "")
        object.__setattr__(s, "telegram_bot_token", "")
        return s

    monkeypatch.setattr(main_module, "load_settings", fake_load)

    rec = asyncio.run(
        main_module.run_premarket(
            trade_date_str="2026-12-07", mock=False, dry_run=False, force=True
        )
    )
    report_path = Path(rec.markdown_path)
    assert rec.skipped_idempotent is False
    assert report_path.exists()
    assert is_degraded_report_file(report_path)

    content = report_path.read_text(encoding="utf-8")
    assert LLM_DEGRADED_MARKER in content
    assert "⚠️ LLM 降級模式" in content
    assert "模擬驗證示範" not in content
    # 下跌行情不得出现写死的看多错乱文案
    assert "領軍" not in content
    assert "隨費半走強" not in content
    assert "-4.29%" in content


def test_adk_failure_degrades_then_auto_upgrades_on_live_recovery(tmp_path, monkeypatch):
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    _patch_collectors(monkeypatch)

    orig_load = main_module.load_settings

    def fake_load():
        s = orig_load()
        object.__setattr__(s, "gemini_api_key", "AQ.fake-test-key")
        object.__setattr__(s, "discord_webhook_url", "")
        object.__setattr__(s, "telegram_bot_token", "")
        return s

    monkeypatch.setattr(main_module, "load_settings", fake_load)

    async def boom(**kwargs):
        raise RuntimeError("simulated ADK failure")

    monkeypatch.setattr(main_module, "run_adk_premarket_team", boom)

    # 1) 首次 ADK 失败：生成降级简报
    rec1 = asyncio.run(
        main_module.run_premarket(
            trade_date_str="2026-12-07", mock=False, dry_run=False, force=False
        )
    )
    report_path = Path(rec1.markdown_path)
    assert rec1.skipped_idempotent is False
    assert is_degraded_report_file(report_path)

    # 2) 若再次 ADK 失败且不传 --force：跳过重复写盘/推播
    rec2 = asyncio.run(
        main_module.run_premarket(
            trade_date_str="2026-12-07", mock=False, dry_run=False, force=False
        )
    )
    assert rec2.skipped_idempotent is True
    assert is_degraded_report_file(report_path)

    # 3) 当 ADK 恢复正常：无需 --force 自动覆盖降级简报为正式版
    async def healthy_adk(settings, run_meta, snapshot, news_bundle):
        return run_mock_premarket_team(run_meta, snapshot, news_bundle)

    monkeypatch.setattr(main_module, "run_adk_premarket_team", healthy_adk)
    rec3 = asyncio.run(
        main_module.run_premarket(
            trade_date_str="2026-12-07", mock=False, dry_run=False, force=False
        )
    )
    assert rec3.skipped_idempotent is False
    assert not is_degraded_report_file(report_path)

    # 4) 已有正式版后，不加 --force 恢复严格幂等跳过
    rec4 = asyncio.run(
        main_module.run_premarket(
            trade_date_str="2026-12-07", mock=False, dry_run=False, force=False
        )
    )
    assert rec4.skipped_idempotent is True


def test_market_snapshot_crash_fails_fast_never_fabricates(tmp_path, monkeypatch):
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)

    def broken_snapshot(s, mode="premarket"):
        raise RuntimeError("upstream snapshot outage")

    monkeypatch.setattr(main_module, "collect_market_snapshot", broken_snapshot)

    with pytest.raises(RuntimeError, match="upstream snapshot outage"):
        asyncio.run(
            main_module.run_premarket(
                trade_date_str="2026-12-07", mock=False, dry_run=False, force=True
            )
        )


def test_rss_crash_degrades_to_empty_list_without_mock_news(tmp_path, monkeypatch):
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        main_module,
        "collect_market_snapshot",
        lambda s, mode="premarket": build_mock_snapshot(s, "2026-12-07"),
    )

    def broken_rss(s):
        raise RuntimeError("rss outage")

    monkeypatch.setattr(main_module, "collect_rss_news", broken_rss)

    orig_load = main_module.load_settings

    def fake_load():
        s = orig_load()
        object.__setattr__(s, "gemini_api_key", "")
        object.__setattr__(s, "discord_webhook_url", "")
        object.__setattr__(s, "telegram_bot_token", "")
        return s

    monkeypatch.setattr(main_module, "load_settings", fake_load)

    rec = asyncio.run(
        main_module.run_premarket(
            trade_date_str="2026-12-07", mock=False, dry_run=False, force=True
        )
    )
    content = Path(rec.markdown_path).read_text(encoding="utf-8")
    assert "RSS 新聞抓取異常" in content
    assert "本次報告正文未直接引用外部 RSS 新聞條目。" in content
    assert "NVIDIA Signals Sustained" not in content  # 绝不塞入 mock 假新闻


def test_degraded_webhook_payloads_surface_warning_badges():
    settings = load_settings()
    snap = build_mock_snapshot(settings, "2026-12-07")
    meta = RunMetadata(
        run_id="test-degraded",
        mode="premarket",
        trade_date_tst="2026-12-07",
        generated_at_tst="2026-12-07 07:20",
        is_mock=False,
        is_llm_degraded=True,
        llm_degraded_reason="Gemini API 額度不足",
    )
    _, report = run_mock_premarket_team(meta, snap, [])
    discord = build_discord_payload(meta, snap, report)
    tg = build_telegram_message(meta, snap, report)

    assert "LLM 降級" in discord["embeds"][0]["title"]
    assert "Gemini API 額度不足" in discord["embeds"][0]["fields"][0]["value"]
    assert "LLM 降級模式" in tg
    assert "Gemini API 額度不足" in tg


def test_http_trust_env_and_aq_key_routing(monkeypatch):
    monkeypatch.delenv("HTTP_TRUST_ENV", raising=False)
    assert get_http_trust_env() is True
    monkeypatch.setenv("HTTP_TRUST_ENV", "false")
    assert get_http_trust_env() is False
    monkeypatch.setenv("HTTP_TRUST_ENV", "0")
    assert get_http_trust_env() is False
    monkeypatch.setenv("HTTP_TRUST_ENV", "true")
    assert get_http_trust_env() is True

    # 验证 AI Studio 新版 AQ. key 填在 GEMINI_API_KEY 时不误切 Vertex AI
    monkeypatch.setattr("src.config_loader.load_dotenv", lambda *a, **kw: None)
    monkeypatch.delenv("VERTEX_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AQ.test-ai-studio-key")
    load_settings()
    assert os.environ.get("GOOGLE_GENAI_USE_VERTEXAI") == "FALSE"

    # 验证显式 VERTEX_API_KEY 才启用 Vertex AI
    monkeypatch.setenv("VERTEX_API_KEY", "AQ.test-vertex-key")
    load_settings()
    assert os.environ.get("GOOGLE_GENAI_USE_VERTEXAI") == "TRUE"


def test_adk_model_fallback_on_503(monkeypatch):
    import src.agents.premarket_team as team_mod

    settings = load_settings()
    object.__setattr__(settings, "gemini_api_key", "AQ.fake-key")
    object.__setattr__(settings, "flash_model", "gemini-3.5-flash-lite")
    object.__setattr__(settings, "pro_model", "gemini-3.6-flash")
    snap = build_mock_snapshot(settings, "2026-12-11")
    meta = RunMetadata(
        run_id="test-503-fb",
        mode="premarket",
        trade_date_tst="2026-12-11",
        generated_at_tst="2026-12-11 07:20",
    )
    expected = run_mock_premarket_team(meta, snap, [])
    tried_pairs: list[tuple[str, str]] = []

    async def fake_once(**kwargs):
        pair = (kwargs["flash_model"], kwargs["pro_model"])
        tried_pairs.append(pair)
        if len(tried_pairs) == 1:
            raise RuntimeError("503 UNAVAILABLE: high demand")
        return expected

    monkeypatch.setattr(team_mod, "_run_adk_once", fake_once)
    a1, a5 = asyncio.run(team_mod.run_adk_premarket_team(settings, meta, snap, []))
    assert tried_pairs == [
        ("gemini-3.5-flash-lite", "gemini-3.6-flash"),
        ("gemini-3.5-flash", "gemini-3.6-flash"),
    ]
    assert a1.us_market_regime == expected[0].us_market_regime
    assert len(a5.scenarios) == 3


def test_unassessable_report_retries_without_locking_the_day(tmp_path, monkeypatch):
    import src.publishers.markdown_renderer as renderer
    from src.publishers.archive_bundle import UNASSESSABLE_MARKER

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(main_module, "now_taipei", lambda: datetime(2026, 12, 7, 16, 25, tzinfo=TAIPEI_TZ))
    monkeypatch.setattr(main_module, "collect_rss_news", lambda s: build_mock_news("2026-12-07"))

    orig_load = main_module.load_settings

    def fake_load():
        s = orig_load()
        object.__setattr__(s, "gemini_api_key", "")
        object.__setattr__(s, "discord_webhook_url", "")
        object.__setattr__(s, "telegram_bot_token", "")
        return s

    monkeypatch.setattr(main_module, "load_settings", fake_load)

    def unassessable_snapshot(s, mode="postmarket"):
        snap = build_mock_snapshot(s, "2026-12-07", mode=mode)
        snap.data_status = "UNASSESSABLE"
        snap.data_gaps = ["關鍵行情覆蓋率 6/8（須齊備）"]
        return snap

    monkeypatch.setattr(main_module, "collect_market_snapshot", unassessable_snapshot)

    # 1) 首次不可评估：写独立标记，不混用 LLM_DEGRADED_MARKER
    rec1 = asyncio.run(main_module.run_postmarket(trade_date_str="2026-12-07"))
    report_path = Path(rec1.markdown_path)
    text1 = report_path.read_text(encoding="utf-8")
    assert UNASSESSABLE_MARKER in text1
    assert LLM_DEGRADED_MARKER not in text1
    assert renderer.is_unassessable_report_file(report_path)
    assert not is_degraded_report_file(report_path)

    # 2) 重跑仍为不可评估：保留旧档不重复推播
    rec2 = asyncio.run(main_module.run_postmarket(trade_date_str="2026-12-07"))
    assert rec2.skipped_idempotent is True

    # 3) 兼容无 HTML 注释的旧档，数据恢复后无需 --force 自动覆盖升级
    report_path.write_text(
        "# 台股盤後覆盤與籌碼策略日報｜2026-12-07\n\n> **資料狀態與動盪評估**｜資料不足／不可評估\n",
        encoding="utf-8",
    )
    assert renderer.is_unassessable_report_file(report_path)
    monkeypatch.setattr(
        main_module,
        "collect_market_snapshot",
        lambda s, mode="postmarket": build_mock_snapshot(s, "2026-12-07", mode=mode),
    )
    rec3 = asyncio.run(main_module.run_postmarket(trade_date_str="2026-12-07"))
    assert rec3.skipped_idempotent is False
    assert not renderer.is_unassessable_report_file(report_path)


def test_degraded_report_is_not_overwritten_by_unassessable_retry(tmp_path, monkeypatch):
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(main_module, "now_taipei", lambda: datetime(2026, 12, 7, 7, 20, tzinfo=TAIPEI_TZ))
    monkeypatch.setattr(main_module, "collect_rss_news", lambda s: build_mock_news("2026-12-07"))

    orig_load = main_module.load_settings

    def fake_load():
        s = orig_load()
        object.__setattr__(s, "gemini_api_key", "AQ.fake-key")
        object.__setattr__(s, "discord_webhook_url", "")
        object.__setattr__(s, "telegram_bot_token", "")
        return s

    monkeypatch.setattr(main_module, "load_settings", fake_load)

    out_path = renderer.report_output_path("2026-12-07", "premarket")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    original = f"{LLM_DEGRADED_MARKER}\n# 台股盤前美股連動早報｜2026-12-07\n保留降級內容\n"
    out_path.write_text(original, encoding="utf-8")

    def unassessable_snapshot(s, mode="premarket"):
        snap = build_mock_snapshot(s, "2026-12-07", mode=mode)
        snap.data_status = "UNASSESSABLE"
        return snap

    monkeypatch.setattr(main_module, "collect_market_snapshot", unassessable_snapshot)
    rec = asyncio.run(main_module.run_premarket(trade_date_str="2026-12-07"))
    assert rec.skipped_idempotent is True
    assert out_path.read_text(encoding="utf-8") == original
