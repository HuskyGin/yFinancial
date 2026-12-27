import json
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from threading import Event, Lock

import httpx
import pandas as pd
import pytest

from scripts import doctor
from src.agents.daily_team import run_rule_based_daily_team
from src.calculators import sentinel_state
from src.collectors import market_data, tw_market_data
from src.config_loader import load_settings
from src.publishers import dashboard, markdown_renderer
from src.schemas.market import QuoteSnapshot, RunMetadata


DAY = "2026-12-24"
US_DAY = "2026-12-23"
PREVIOUS = "2026-12-22"
NOW = datetime(2026, 12, 24, 17, tzinfo=timezone(timedelta(hours=8)))
ALERT_PATH = "reports/alerts/2026/12/2026-12-24-1500-L3-test-event.md"
ALERT_HEADING = "## 近 24 小時市場動盪哨兵活躍警訊（L3/L4）"


@pytest.mark.parametrize("repair", ["yahoo", "stooq", "neither"])
def test_critical_us_close_recovery(monkeypatch, repair):
    yahoo_attempts = []
    stooq_attempts = []

    def download(tickers, *, timeout, start, end):
        yahoo_attempts.append((tickers, start, end))
        if tickers == ["^SOX"]:
            assert start == "2026-12-09" and end == DAY
            days = [PREVIOUS if repair == "yahoo" else "2026-12-21", US_DAY]
            return pd.DataFrame({"Close": [100, 101]}, index=pd.to_datetime(days))
        closes = {
            (ticker, "Close"): {
                PREVIOUS if ticker != "^SOX" else "2026-12-21": 100, US_DAY: 101, DAY: 102,
            }
            for ticker in tickers
        }
        frame = pd.DataFrame(closes)
        frame.index = pd.to_datetime(frame.index)
        return frame

    def stooq(ticker, name, unit, *, cutoff):
        stooq_attempts.append((ticker, cutoff))
        return QuoteSnapshot(
            ticker=ticker, name=name, unit=unit, source="stooq", close=101, prev_close=100,
            change_pct=1, as_of_date=US_DAY, prev_as_of_date=PREVIOUS if repair == "stooq" else "2026-12-20",
        )

    monkeypatch.setattr(market_data, "_download_yahoo", download)
    monkeypatch.setattr(market_data, "_fetch_stooq_fallback", stooq)
    snapshot = market_data.collect_market_snapshot(
        load_settings(), trade_date_tst=DAY, include_tw_market=False, use_cache=False,
    )
    assert [tickers for tickers, _, _ in yahoo_attempts[1:]] == [["^SOX"]]
    assert stooq_attempts == ([] if repair == "yahoo" else [("^SOX", US_DAY)])
    quote = snapshot.us_indices["^SOX"]
    assert quote.source == ("stooq" if repair == "stooq" else "yfinance")
    if repair == "neither":
        assert quote.prev_as_of_date == "2026-12-21"
        assert snapshot.data_status == "UNASSESSABLE"
        assert any("^SOX 前收" in gap for gap in snapshot.data_gaps)
    else:
        assert quote.prev_as_of_date == PREVIOUS
        assert snapshot.data_status != "UNASSESSABLE"


def test_stooq_uses_two_latest_bars_at_or_before_cutoff(monkeypatch):
    def response(request):
        assert request.url.params["s"] == "^sox"
        return httpx.Response(200, text=(
            "Date,Open,High,Low,Close\n2026-12-24,0,0,0,101\n2026-12-23,0,0,0,100\n"
            "2026-12-21,0,0,0,98\n2026-12-22,0,0,0,99\n"
        ))

    client = httpx.Client
    monkeypatch.setattr(market_data.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(response), **kwargs))
    quote = market_data._fetch_stooq_fallback("^SOX", "費半", cutoff=US_DAY)
    assert (quote.as_of_date, quote.prev_as_of_date, quote.close, quote.prev_close) == (US_DAY, PREVIOUS, 100, 99)


def test_tpex_throttles_only_its_host_and_bounds_retries(monkeypatch):
    lock = Lock()
    tpex_started = Event()
    other_host_overlapped = Event()
    attempts = Counter()
    active_tpex = peak_tpex = 0

    def response(request):
        nonlocal active_tpex, peak_tpex
        endpoint = request.url.path.rsplit("/", 1)[-1]
        is_tpex = request.url.host == "www.tpex.org.tw"
        with lock:
            attempts[endpoint] += 1
            attempt = attempts[endpoint]
            if is_tpex:
                active_tpex += 1
                peak_tpex = max(peak_tpex, active_tpex)
        if not is_tpex:
            if endpoint == "FMTQIK" and attempt == 1:
                assert tpex_started.wait(2)
                other_host_overlapped.set()
            return httpx.Response(200, json=[])
        try:
            tpex_started.set()
            assert other_host_overlapped.wait(2)
            if endpoint == "tpex_mainboard_quotes" and attempt == 1:
                raise httpx.ReadTimeout("synthetic timeout", request=request)
            if endpoint == "tpex_mainboard_quotes" and attempt == 2:
                return httpx.Response(429)
            if endpoint == "tpex_index":
                return httpx.Response(503)
            if endpoint == "mopsfin_t187ap04_O":
                return httpx.Response(404)
            return httpx.Response(200, json=[{"Date": DAY}])
        finally:
            with lock:
                active_tpex -= 1

    client = httpx.Client

    def mock_client(**kwargs):
        assert kwargs["timeout"] == httpx.Timeout(20.0, connect=10.0)
        return client(transport=httpx.MockTransport(response), **kwargs)

    monkeypatch.setattr(tw_market_data.httpx, "Client", mock_client)
    monkeypatch.setattr(tw_market_data, "TW_HTTP_RETRY_BACKOFF_SECONDS", (0, 0))
    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", lambda *args, **kwargs: {})
    snapshot = tw_market_data.collect_tw_market_snapshot(load_settings(), DAY, persist_history=False)
    assert peak_tpex == 1 and other_host_overlapped.is_set()
    assert attempts["tpex_mainboard_quotes"] == attempts["tpex_index"] == 3
    assert attempts["mopsfin_t187ap04_O"] == 1
    assert "TPEx 櫃買指數：HTTP 503" in snapshot.data_gaps
    assert "MOPS 上櫃重訊：HTTP 404" in snapshot.data_gaps


def _alert(slug, stamp, level="L3"):
    return {
        "event_fingerprint": f"{DAY}:{slug}", "first_seen_at_tst": stamp.isoformat(),
        "last_pushed_at_tst": stamp.isoformat(), "last_alert_level": level, "last_tsi_score": 75,
        "last_verification_status": "官方公告", "push_count": 2, "last_report_path": ALERT_PATH,
    }


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_recent_alerts_render_above_both_daily_reports(tmp_path):
    path = tmp_path / "alerts_seen.json"
    events = {
        "boundary": _alert("boundary", NOW - timedelta(hours=24)),
        "recent": _alert("recent", NOW.astimezone(timezone.utc) - timedelta(hours=2)),
        "old": _alert("old", NOW - timedelta(hours=25)),
        "future": _alert("future", NOW + timedelta(seconds=1)),
    }
    assert sentinel_state.load_recent_pushed_alerts(NOW, path=path) == []
    _write(path, {"version": 1, "events": events})
    alerts = sentinel_state.load_recent_pushed_alerts(NOW, path=path)
    assert [alert.event_fingerprint for alert in alerts] == [f"{DAY}:recent", f"{DAY}:boundary"]
    settings = load_settings()
    for mode in ("premarket", "postmarket"):
        snapshot = market_data.build_mock_snapshot(settings, DAY, mode)
        meta = RunMetadata(run_id="test", mode=mode, trade_date_tst=DAY, generated_at_tst="2026-12-24 17:00")
        outputs = run_rule_based_daily_team(settings, meta, snapshot, [])
        if mode == "premarket":
            renderer = markdown_renderer.render_premarket_markdown
            args = (meta, snapshot, outputs.us_linkage, outputs.report, [])
            first_section = "## 一、30 秒核心摘要"
        else:
            renderer = markdown_renderer.render_postmarket_markdown
            args = (meta, snapshot, outputs.us_linkage, outputs.tw_chips, outputs.supply_chain, outputs.report, None, [])
            first_section = "## 一句話定調"
        assert ALERT_HEADING not in renderer(*args)
        report = renderer(*args, recent_alerts=alerts)
        assert report.index(ALERT_HEADING) < report.index(first_section)
        assert f"../../{ALERT_PATH.removeprefix('reports/')}" in report
        assert "最後推播 2026-12-24 15:00 TST" in report
    path.write_bytes(b"invalid JSON")
    assert sentinel_state.load_recent_pushed_alerts(NOW, path=path) == []


def test_dashboard_reads_all_four_sections_and_writes_atomically(tmp_path):
    reports, state = tmp_path / "reports", tmp_path / "state"
    dated = reports / "2026/12"
    dated.mkdir(parents=True)
    (dated / f"{DAY}-premarket.md").write_text(
        "> **資料健康狀態**：🟢 全部來源正常\n> **動盪風險燈號**：🔵 **L1 觀察**\n"
        "> **稽核狀態**｜✅ A6 通過\n", encoding="utf-8",
    )
    (dated / f"{DAY}-postmarket.md").write_text(
        "> **資料狀態與動盪評估**｜資料不足／不可評估\n", encoding="utf-8",
    )
    weekly = reports / "weekly-eval/2026-W51-strategy-eval.md"
    weekly.parent.mkdir()
    weekly.touch()
    _write(state / "alerts_seen.json", {"events": {
        "recent": _alert("recent", NOW - timedelta(hours=2)),
        "week": _alert("week", NOW - timedelta(days=3)),
        "old": _alert("excluded-event", NOW - timedelta(days=8)),
    }})
    _write(state / "tw_chips_history.json", {DAY: {
        "institutional": {"foreign_net_bn": 123.45, "foreign_streak_days": 2},
        "futures": {"foreign_tx_net_oi": -1000, "foreign_tx_oi_change": 100},
    }})
    _write(state / "paper_eval_summary.json", {
        "window_start": "2026-11-27", "as_of_date": DAY,
        "by_strategy": {"balanced": {"sample_count": 5, "win_rate_5d_pct": 60, "avg_return_5d_pct": 2.5}},
        "calibration_suggestions": ["等待更多樣本"],
    })
    expected = dashboard.render_dashboard_markdown(reports, state, now=NOW)
    target = dashboard.write_dashboard_markdown(reports, state, now=NOW)
    assert target.read_text(encoding="utf-8") == expected and not list(reports.glob("tmp*"))
    for value in (
        "✅ A6 通過", "資料不足／不可評估", "近 24 小時 | L3", "近 7 日 | L3", "官方公告 | 2",
        "](alerts/2026/12/", "外資 | +123.45 | 連買 2 天", "-1,000 口", "+100 口",
        "](weekly-eval/2026-W51-strategy-eval.md)", "均衡 | 5 | — | 60.00%", "2.50%", "等待更多樣本",
    ):
        assert value in expected
    assert "excluded-event" not in expected


def test_doctor_offline_redacts_credentials_and_detects_calendar_difference(tmp_path, monkeypatch, capsys):
    shutil.copytree(doctor.ROOT / "config", tmp_path / "config")
    shutil.copytree(doctor.ROOT / "state", tmp_path / "state")
    calendar = tmp_path / "infra/cloudflare-worker/src/taiwan_calendar.js"
    calendar.parent.mkdir(parents=True)
    shutil.copy(doctor.ROOT / "infra/cloudflare-worker/src/taiwan_calendar.js", calendar)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "DASHBOARD.md").touch()
    monkeypatch.setattr(doctor, "ROOT", tmp_path)
    monkeypatch.setattr(doctor.sys, "argv", ["doctor.py", "--offline"])
    monkeypatch.setenv("VERTEX_API_KEY", "synthetic-secret-vertex")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/synthetic-secret-webhook")
    assert doctor.main() == 0
    out = capsys.readouterr().out
    assert "Vertex AI" in out and "VERTEX_API_KEY SET" in out and "| SKIP |" in out
    assert "synthetic-secret" not in out and "https://" not in out
    original = calendar.read_text(encoding="utf-8")
    calendar.write_text(original.replace("2026-12-25", "2026-12-24"), encoding="utf-8")
    assert doctor.main() == 1
    assert "| FAIL | 台湾休市日历不一致" in capsys.readouterr().out
