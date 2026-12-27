"""纸上绩效、归档交接与外部数据源故障回归。"""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from threading import Event

import httpx
import pandas as pd
import pytest

from src import main
from src.agents import daily_team
from src.calculators import paper_tracker as tracker
from src.collectors import market_data, news_rss, tw_market_data
from src.config_loader import PROJECT_ROOT, TAIPEI_TZ, load_settings
from src.publishers import archive_bundle, markdown_renderer, webhooks
from src.schemas.market import RunMetadata
from src.schemas.paper_eval import PAPER_DISCLAIMER, PaperAllocation, PaperEvalSummary, PaperLedger, PaperLedgerEntry
from src.schemas.reports import NotificationPayload, NotificationResult

DAY = date(2026, 12, 14)
AS_OF = date(2026, 12, 26)
ENTRY_BARS = [date(2026, 12, day) for day in range(15, 20)]
ARCHIVER = Path(archive_bundle.__file__).resolve()


def allocation(ticker="2330.TW", *, price=100, weight=60, stop=5, asset_type="stock"):
    return PaperAllocation(
        ticker=ticker, entry_ref_price=price, target_weight_pct=weight, stop_loss_pct=stop, asset_type=asset_type,
    )


def entry(day=DAY, style="balanced", allocations=None, band="L2"):
    return PaperLedgerEntry(
        trade_date_tst=day, mode="postmarket", strategy_id=style, tsi_band=band,
        recorded_at=f"{day}T10:00:00+00:00", allocations=allocations or [allocation()],
    )


def ledger_of(*entries):
    return PaperLedger(entries={item.entry_id: item for item in entries})


def bars(days, *, opening=105, high=112, low=102, close=110):
    return [{"date": day.isoformat(), "open": opening, "high": high, "low": low, "close": close} for day in days]


def run_meta(day=DAY, mode="postmarket"):
    return RunMetadata(
        run_id="paper-test", mode=mode, trade_date_tst=day.isoformat(),
        generated_at_tst=f"{day} 16:30",
    )


def test_exact_fees_cash_gap_stop_and_intraday_drawdown():
    plan = entry(allocations=[allocation(), allocation("0050.TW", weight=20, asset_type="etf")])
    stock = bars(ENTRY_BARS)
    stock[1] = bars(ENTRY_BARS[1:2], opening=90, high=101, low=83, close=99)[0]
    etf = bars(ENTRY_BARS, opening=102, high=110, low=101, close=109)
    etf[3]["low"] = 97

    def fetch(tickers, start, end):
        assert tickers == ["0050.TW", "2330.TW"]
        assert (start, end) == ("2026-12-15", "2026-12-26")
        return {"2330.TW": stock, "0050.TW": etf}

    before = ledger_of(plan)
    after = tracker.evaluate_paper_ledger(before, AS_OF, fetch)
    result = after.entries[plan.entry_id].evaluation

    def net(price, tax):
        return (price * (1 - 0.001425 - tax) / (100 * (1 + 0.001425)) - 1) * 100

    assert before.entries[plan.entry_id].evaluation is None
    assert result.status == "COMPLETED_5D"
    assert result.return_1d_pct == pytest.approx(.6 * net(110, .003) + .2 * net(109, .001))
    assert result.return_5d_pct == pytest.approx(.6 * net(90, .003) + .2 * net(109, .001))
    assert result.max_drawdown_5d_pct == pytest.approx(.6 * net(90, .003) + .2 * net(97, .001))
    assert result.stopped_tickers == ["2330.TW"]
    tracker.evaluate_paper_ledger(after, AS_OF, lambda *_: pytest.fail("结案条目无需下载"))


def test_stop_threshold_inclusive_and_drawdown_clamped_to_zero():
    plan = entry(allocations=[allocation(stop=20)])
    near_stop = bars(ENTRY_BARS)
    near_stop[0]["low"] = 80
    stopped = tracker.evaluate_paper_ledger(ledger_of(plan), AS_OF, lambda *_: {"2330.TW": near_stop})
    ev = stopped.entries[plan.entry_id].evaluation
    assert ev.stopped_tickers == ["2330.TW"]
    assert ev.return_1d_pct == ev.return_5d_pct == ev.max_drawdown_5d_pct
    rising = tracker.evaluate_paper_ledger(ledger_of(plan), AS_OF, lambda *_: {"2330.TW": bars(ENTRY_BARS)})
    assert rising.entries[plan.entry_id].evaluation.max_drawdown_5d_pct == 0.0


def test_trade_days_missing_prices_and_partial_recovery():
    plan = entry(allocations=[allocation(), allocation("0050.TW", weight=20, asset_type="etf")])
    original = ledger_of(plan)
    history = {"2330.TW": bars(ENTRY_BARS), "0050.TW": bars(ENTRY_BARS[:1] + ENTRY_BARS[2:])}
    result = tracker.evaluate_paper_ledger(original, AS_OF, lambda *_: history)
    evaluation = result.entries[plan.entry_id].evaluation
    assert evaluation.status == "PARTIAL_1D" and evaluation.evaluated_days == 1
    assert evaluation.return_5d_pct is None and "0050.TW" in evaluation.data_gaps[0]
    history["0050.TW"] = bars(ENTRY_BARS)
    recovered = tracker.evaluate_paper_ledger(result, AS_OF, lambda *_: history)
    assert recovered.entries[plan.entry_id].evaluation.status == "COMPLETED_5D"

    only = ledger_of(entry())
    delayed = tracker.evaluate_paper_ledger(
        only, AS_OF, lambda *_: {"2330.TW": bars(ENTRY_BARS[1:])},
        is_trading_session=lambda day: day in ENTRY_BARS,
    )
    assert delayed.entries[plan.entry_id].evaluation.status == "INSUFFICIENT_DATA"
    assert "2026-12-15" in delayed.entries[plan.entry_id].evaluation.data_gaps[0]
    recent = tracker.evaluate_paper_ledger(only, DAY + timedelta(days=10), lambda *_: {})
    assert recent.entries[plan.entry_id].evaluation is None


def test_summary_28_days_tsi_reward_risk_and_minimum_sample_size():
    plans = [
        entry(DAY + timedelta(days=offset), "aggressive", [allocation(price=120)], "L3-L4")
        for offset in range(3)
    ]
    plans += [entry(style="conservative", band="L0-L1"), entry(style="balanced")]
    plans.append(entry(AS_OF - timedelta(days=29), style="conservative", band="L0-L1"))
    plans.append(entry(AS_OF, style="balanced"))
    result = tracker.evaluate_paper_ledger(
        ledger_of(*plans), AS_OF, lambda *_: {"2330.TW": bars(ENTRY_BARS + [date(2026, 12, d) for d in (21, 22, 23)])},
    )
    summary = tracker.build_paper_eval_summary(result, AS_OF)
    assert summary.week_label == "2026-W52"
    assert summary.sample_count == summary.completed_5d_count == 5
    assert summary.by_strategy["aggressive"].win_rate_5d_pct == 0.0
    assert summary.by_tsi_band["L3-L4"].stop_loss_rate_pct == 100.0
    assert summary.by_strategy["aggressive"].reward_risk_ratio is None
    assert len(summary.calibration_suggestions) == 1 and "積極" in summary.calibration_suggestions[0]

    mixed = plans[0].model_copy(update={"tsi_band": "L0-L1"})
    result.entries[mixed.entry_id].tsi_band = mixed.tsi_band
    mixed_summary = tracker.build_paper_eval_summary(result, AS_OF)
    assert mixed_summary.by_tsi_band["L0-L1"].reward_risk_ratio > 0


def test_record_idempotency_force_revisions_and_concurrent_writes(tmp_path):
    settings = load_settings()
    meta = run_meta()
    snapshot = market_data.build_mock_snapshot(settings, DAY.isoformat(), "postmarket")
    outputs = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    strategy = outputs.strategy_output
    path = tmp_path / "ledger.json"
    cutoff = DAY - timedelta(days=90)
    old = ledger_of(entry(cutoff), entry(cutoff - timedelta(days=1)))
    archive_bundle.write_state_json(path, old.model_dump(mode="json"))
    stamp = datetime(2026, 12, 14, 8, tzinfo=timezone.utc)

    def record(seconds):
        candidate = strategy.model_copy(update={"mode": "premarket" if seconds % 2 else "postmarket"})
        return tracker.record_paper_strategies(candidate, "L2", path=path, now=stamp + timedelta(seconds=seconds))

    with ThreadPoolExecutor(6) as workers:
        assert all(workers.map(record, range(6)))
    saved = tracker.load_paper_ledger(path)
    assert len(saved.entries) == 7 and entry(cutoff).entry_id in saved.entries
    key = f"{DAY}:postmarket:balanced"
    candidate = saved.entries[key]
    candidate.evaluation = tracker.PaperEvaluation(
        status="COMPLETED_5D", as_of_date=AS_OF, evaluated_days=5, return_1d_pct=1, return_5d_pct=2,
    )
    archive_bundle.write_state_json(path, saved.model_dump(mode="json"))
    assert record(8).entries[key].evaluation == candidate.evaluation

    revised = strategy.model_copy(deep=True)
    balanced = next(plan for plan in revised.plans if plan.blueprint.strategy_id == "balanced")
    changed_ticker = balanced.blueprint.allocations[0].ticker
    for tier in balanced.tiers:
        for position in tier.positions:
            if position.ticker == changed_ticker:
                position.unit_price_twd += 1.0
    changed = tracker.record_paper_strategies(
        revised, "L2", path=path, now=stamp + timedelta(seconds=10),
    )
    assert changed.entries[key].evaluation is None
    # 较早的周报成果抵达时，不能复原被强制更新的策略或覆盖其他条目。
    merged = archive_bundle.merge_paper_ledger_data(
        changed.model_dump(mode="json"), saved.model_dump(mode="json"), as_of=AS_OF, evaluations_only=True,
    )
    assert merged["entries"][key]["evaluation"] is None
    assert f"{DAY}:premarket:balanced" in merged["entries"]


def test_empty_defaults_and_a8_read_only_injection(tmp_path, monkeypatch):
    for relative, model in (
        (archive_bundle.PAPER_LEDGER_PATH, PaperLedger), (archive_bundle.PAPER_SUMMARY_PATH, PaperEvalSummary),
    ):
        assert model.model_validate_json((PROJECT_ROOT / relative).read_bytes()) == model()
    settings = load_settings()
    meta = run_meta(AS_OF)
    snapshot = market_data.build_mock_snapshot(settings, AS_OF.isoformat(), "postmarket")
    path = tmp_path / "summary.json"
    monkeypatch.setattr(daily_team, "load_paper_eval_summary", lambda: tracker.load_paper_eval_summary(path))
    for corrupted in (None, b"{bad", b'{"version": 99}'):
        if corrupted:
            path.write_bytes(corrupted)
        state, _ = daily_team._build_initial_daily_state(settings, meta, snapshot, [], None)
        assert state["paper_eval_summary_json"] == "{}"
    ledger, fetch = tracker.mock_paper_inputs(AS_OF)
    summary = tracker.build_paper_eval_summary(tracker.evaluate_paper_ledger(ledger, AS_OF, fetch), AS_OF)
    payload = summary.model_dump_json().encode("utf-8")
    path.write_bytes(payload)
    state, _ = daily_team._build_initial_daily_state(settings, meta, snapshot, [], None)
    assert json.loads(state["paper_eval_summary_json"])["sample_count"] == 3
    assert path.read_bytes() == payload


def test_archive_notify_and_idempotency_end_to_end(tmp_path, monkeypatch):
    generate, archive = tmp_path / "generate", tmp_path / "archive"
    generate.mkdir()
    archive.mkdir()
    ledger, fetch = tracker.mock_paper_inputs(AS_OF)
    for root in (generate, archive):
        archive_bundle.write_state_json(root / archive_bundle.PAPER_LEDGER_PATH, ledger.model_dump(mode="json"))
    monkeypatch.setattr(main, "PROJECT_ROOT", generate)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", generate / "reports")
    monkeypatch.setattr(main, "fetch_tw_ohlc_history", fetch)
    # 这里使用合成交易日历，和固定收益场景对应。
    mock_days = {date.fromisoformat(bar["date"]) for rows in fetch(
        sorted(a.ticker for item in ledger.entries.values() for a in item.allocations),
        "2026-01-01", AS_OF.isoformat(),
    ).values() for bar in rows}
    monkeypatch.setattr(main, "is_taiwan_trading_day", lambda day, _: day in mock_days)
    bundle = generate / "bundle"
    payload_path = bundle / "notification.json"
    args = ["--mode", "weekly-eval", "--date", str(AS_OF), "--notification-payload", str(payload_path)]
    assert main.main(args) == 0
    payload = NotificationPayload.model_validate_json(payload_path.read_bytes())
    report = generate / payload.relative_report_path
    assert "風報比" in report.read_text(encoding="utf-8")
    assert PAPER_DISCLAIMER in report.read_text(encoding="utf-8")
    assert payload.weekly_eval.sample_count == 3
    assert main.main(args) == 0

    prepared = subprocess.run(
        [sys.executable, "-I", str(ARCHIVER), "prepare", str(bundle)], cwd=generate,
        capture_output=True, text=True, check=True,
    )
    assert prepared.stdout.strip() == payload.relative_report_path
    live_addition = entry(date(2026, 12, 25), "balanced")
    live = archive_bundle.merge_paper_ledger_data(
        ledger.model_dump(mode="json"), ledger_of(live_addition).model_dump(mode="json"), as_of=AS_OF,
    )
    archive_bundle.write_state_json(archive / archive_bundle.PAPER_LEDGER_PATH, live)
    applied = subprocess.run(
        [sys.executable, "-I", str(ARCHIVER), "apply", str(bundle)], cwd=archive,
        capture_output=True, text=True, check=True,
    )
    assert applied.stdout.strip() == payload.relative_report_path
    merged = tracker.load_paper_ledger(archive / archive_bundle.PAPER_LEDGER_PATH)
    assert len(merged.entries) == 4
    assert merged.entries[live_addition.entry_id].evaluation is None
    assert sum(e.evaluation is not None for e in merged.entries.values()) == 3
    assert tracker.load_paper_eval_summary(archive / archive_bundle.PAPER_SUMMARY_PATH) == payload.weekly_eval

    monkeypatch.setattr(main, "PROJECT_ROOT", archive)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", archive / "reports")
    settings = replace(load_settings(), discord_webhook_url="https://example.invalid/discord",
                       telegram_bot_token="mock", telegram_chat_id="123", github_repo_url="https://example.invalid/repo")
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    sent = []
    monkeypatch.setattr(webhooks, "_post_with_retry", lambda url, body, **kw: sent.append(body))
    notify = ["--notify-only", "--notification-payload", str(payload_path), "--report-commit-sha", "a" * 40]
    assert main.main(notify) == main.main(notify) == 0
    assert len(sent) == 2
    assert sent[0]["allowed_mentions"] == {"parse": []}
    assert PAPER_DISCLAIMER in sent[1]["text"]
    assert "a" * 40 in sent[0]["embeds"][0]["url"]
    (archive / payload.relative_report_path).write_text("tampered", encoding="utf-8")
    assert main.main(notify) == 1


def test_mock_dry_run_never_reads_real_state_or_calls_yahoo(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    for name in ("load_paper_ledger", "save_paper_week", "load_settings", "fetch_tw_ohlc_history"):
        monkeypatch.setattr(main, name, lambda *a, **kw: pytest.fail("预览不访问真实状态或网络"))
    assert main.main(["--mode", "weekly-eval", "--mock", "--dry-run", "--date", str(AS_OF)]) == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["premarket", "postmarket"])
def test_daily_archive_merges_only_its_revision(tmp_path, mode):
    generate, archive, bundle = (tmp_path / name for name in ("generate", "archive", "bundle"))
    other_mode = "premarket" if mode == "postmarket" else "postmarket"
    old = entry()
    old.mode = mode
    old.recorded_at = f"{DAY}T14:00:00+08:00"
    old.evaluation = tracker.PaperEvaluation(status="PARTIAL_1D", as_of_date=AS_OF, evaluated_days=1, return_1d_pct=2)
    revised = old.model_copy(deep=True)
    revised.recorded_at = f"{DAY}T11:00:00+00:00"
    revised.allocations[0].entry_ref_price = 110
    unrelated = entry()
    unrelated.mode = other_mode
    unrelated.allocations[0].entry_ref_price = 75
    current = unrelated.model_copy(deep=True)
    current.allocations[0].entry_ref_price = 80
    for root, ledger in ((generate, ledger_of(revised, unrelated)), (archive, ledger_of(old, current))):
        archive_bundle.write_state_json(root / archive_bundle.PAPER_LEDGER_PATH, ledger.model_dump(mode="json"))
    relative = Path(f"reports/2026/12/{DAY}-{mode}.md")
    report = generate / relative
    report.parent.mkdir(parents=True)
    report.write_text("paper", encoding="utf-8")
    archive_bundle.write_state_json(bundle / "notification.json", {
        "run_meta": {"mode": mode, "trade_date_tst": str(DAY)},
        "relative_report_path": relative.as_posix(), "report_sha256": sha256(b"paper").hexdigest(),
    })
    for phase, cwd in (("prepare", generate), ("apply", archive)):
        subprocess.run(
            [sys.executable, "-I", str(ARCHIVER), phase, str(bundle)], cwd=cwd,
            capture_output=True, text=True, check=True,
        )
    delta = tracker.load_paper_ledger(bundle / archive_bundle.PAPER_LEDGER_PATH)
    assert list(delta.entries) == [revised.entry_id]
    archived = tracker.load_paper_ledger(archive / archive_bundle.PAPER_LEDGER_PATH)
    assert archived.entries[revised.entry_id].allocations[0].entry_ref_price == 110
    assert archived.entries[revised.entry_id].evaluation is None
    assert archived.entries[current.entry_id] == current


@pytest.mark.parametrize("path", ["../2026-W52", "2026-W00", "2026-W54", "2026-w52", "2026-W52/"])
def test_weekly_archive_rejects_unsafe_paths(tmp_path, monkeypatch, path):
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    with pytest.raises(ValueError):
        markdown_renderer.weekly_eval_output_path(path)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    archive_bundle.write_state_json(bundle / "notification.json", {
        "run_meta": {"mode": "weekly_eval", "trade_date_tst": str(AS_OF)},
        "weekly_eval": {"version": 1, "as_of_date": str(AS_OF), "week_label": "2026-W52"},
        "relative_report_path": f"reports/weekly-eval/{path}-strategy-eval.md",
        "report_sha256": "a" * 64,
    })
    with pytest.raises(ValueError):
        archive_bundle.apply_bundle(bundle)


def test_weekly_path_rejects_linked_report_directory(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = reports / "weekly-eval"
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", reports)
    with pytest.raises(ValueError, match="符号链接"):
        markdown_renderer.weekly_eval_output_path("2026-W52")
    assert list(outside.iterdir()) == []


def test_yahoo_serial_cache_init_and_missing_symbol_retry(monkeypatch):
    initialized = []
    calls = []
    entered, release = Event(), Event()
    frame = pd.DataFrame(
        {"Open": [101, 100], "High": [112, 111], "Low": [98, 97], "Close": [108, 104]},
        index=pd.DatetimeIndex(["2026-12-17", "2026-12-15"]),
    )
    monkeypatch.setattr(market_data, "_YAHOO_CACHE", None)
    monkeypatch.setattr(market_data.yf, "set_tz_cache_location", initialized.append)

    def download(tickers, **options):
        calls.append((tickers.copy(), options))
        assert not options["threads"]
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
        if len(tickers) > 1:
            return pd.concat({"2330.TW": frame}, axis=1)
        return frame

    monkeypatch.setattr(market_data.yf, "download", download)
    with ThreadPoolExecutor(2) as executor:
        first = executor.submit(market_data.fetch_tw_ohlc_history, ["2330.TW", "0050.TW"], "2026-12-15", "2026-12-17")
        assert entered.wait(3)
        second = executor.submit(market_data._fetch_yfinance_batch, ["2330.TW"], parallel=True)
        assert len(calls) == 1
        release.set()
        history = first.result(timeout=4)
        assert second.result(timeout=4)["2330.TW"]["close"] == 108
    assert len(initialized) == 1 and "yfinancial-yahoo-" in Path(initialized[0]).name
    assert len(calls) == 3 and calls[0][1]["end"] == "2026-12-18"
    assert list(history) == ["2330.TW", "0050.TW"]
    assert [row["date"] for row in history["0050.TW"]] == ["2026-12-15", "2026-12-17"]


@pytest.mark.parametrize("failure", [sqlite3.OperationalError("database is locked"), RuntimeError("HTTP 429")])
def test_yahoo_batch_failure_uses_bounded_serial_fallback(monkeypatch, failure):
    frame = pd.DataFrame({"Close": [100, 105]}, index=pd.DatetimeIndex(["2026-12-14", "2026-12-15"]))
    attempts = []

    def download(tickers, **kwargs):
        attempts.append(tickers)
        if len(tickers) != 1 or tickers == ["0050.TW"]:
            raise failure
        return frame

    monkeypatch.setattr(market_data, "_download_yahoo", download)
    assert market_data._fetch_yfinance_batch(["2330.TW", "0050.TW"], "2026-12-15")["2330.TW"]["change_pct"] == 5
    assert attempts == [["2330.TW", "0050.TW"], ["2330.TW"], ["0050.TW"]]


def test_rss_429_twse_outage_and_gemini_failure_degrade_and_record(tmp_path, monkeypatch):
    settings = replace(load_settings(), gemini_api_key="fixture", rss_sources={
        "feeds": [{"name": "Fixture", "url": "https://example.invalid/rss", "source_tier": 1}],
    })
    real_client = httpx.Client

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(lambda request: httpx.Response(429)), **kwargs)

    monkeypatch.setattr(news_rss.httpx, "Client", client)
    rss = news_rss.collect_rss_news(settings)
    assert rss.health.status == "FAILED" and rss.health.failed_feeds == ["Fixture"]
    monkeypatch.setattr(market_data, "_fetch_yfinance_batch", lambda *a, **kw: {})
    monkeypatch.setattr(tw_market_data, "load_chips_history", lambda: {})
    official = tw_market_data.collect_tw_market_snapshot(settings, DAY.isoformat(), persist_history=False)
    assert official.institutional.total_net_bn is None
    assert any("429" in issue for issue in official.data_gaps)

    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 14, 16, 31, tzinfo=TAIPEI_TZ))
    monkeypatch.setattr(main, "persist_market_snapshot", lambda *a, **kw: None)
    snapshot = market_data.build_mock_snapshot(settings, DAY.isoformat(), "postmarket")
    for quotes in (snapshot.tw_benchmarks, snapshot.tw_market.ai_supply_chain, snapshot.tw_market.core_etfs):
        for quote in quotes.values():
            quote.source = "twse"
    monkeypatch.setattr(main, "collect_market_snapshot", lambda *a, **kw: snapshot)

    async def unavailable(**kwargs):
        raise RuntimeError("offline Gemini 503 fixture")

    monkeypatch.setattr(main, "run_adk_daily_team", unavailable)
    assert main.main(["--mode", "postmarket", "--date", str(DAY), "--skip-notify"]) == 0
    report = markdown_renderer.report_output_path(str(DAY), "postmarket").read_text(encoding="utf-8")
    assert "LLM 降級模式" in report and "RSS" in report
    saved = tracker.load_paper_ledger(tmp_path / archive_bundle.PAPER_LEDGER_PATH)
    assert len(saved.entries) == 3


def test_corrupt_ledger_does_not_block_daily_report_or_notification(tmp_path, monkeypatch, caplog):
    settings = load_settings()
    snapshot = market_data.build_mock_snapshot(settings, DAY.isoformat(), "postmarket")
    for quotes in (snapshot.tw_benchmarks, snapshot.tw_market.ai_supply_chain, snapshot.tw_market.core_etfs):
        for quote in quotes.values():
            quote.source = "twse"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 14, 16, 31, tzinfo=TAIPEI_TZ))
    monkeypatch.setattr(main, "collect_market_snapshot", lambda settings, mode: snapshot)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])
    report = markdown_renderer.report_output_path(str(DAY), "postmarket")
    ledger = tmp_path / archive_bundle.PAPER_LEDGER_PATH
    ledger.parent.mkdir()
    ledger.write_bytes(b"{damaged")
    record = main.record_paper_strategies

    def record_after_report(*args, **kwargs):
        assert report.is_file()
        return record(*args, **kwargs)

    deliveries = []

    def deliver(**kwargs):
        deliveries.append(kwargs["relative_report_path"])
        return NotificationResult(status="sent", discord_sent=True)

    monkeypatch.setattr(main, "record_paper_strategies", record_after_report)
    monkeypatch.setattr(main, "send_notifications", deliver)
    args = ["--mode", "postmarket", "--date", str(DAY)]
    assert main.main(args) == 0
    assert deliveries == [report.relative_to(tmp_path).as_posix()]
    assert "纸上账本记录失败，保留主日报交付" in caplog.text
    assert ledger.read_bytes() == b"{damaged"

    bundle = tmp_path / "bundle"
    metadata = bundle / "notification.json"
    assert main.main([*args, "--force", "--skip-notify", "--notification-payload", str(metadata)]) == 0
    assert archive_bundle.prepare_bundle(bundle) == report.relative_to(tmp_path)
    assert archive_bundle.apply_bundle(bundle) == report.relative_to(tmp_path)
    assert main.main(["--notify-only", "--notification-payload", str(metadata), "--report-commit-sha", "a" * 40]) == 0
    assert len(deliveries) == 2
