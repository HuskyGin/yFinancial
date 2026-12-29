import asyncio
import json
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event

import httpx
import pytest
import yaml

from src import main
from src.agents import daily_team
from src.collectors import market_data, news_rss
from src.config_loader import TAIPEI_TZ, load_settings
from src.publishers import archive_bundle, markdown_renderer, webhooks
from src.schemas.market import RunMetadata
from src.schemas.reports import NotificationPayload

DAY = "2026-12-07"
SHA = "a" * 40


@pytest.fixture
def report_root(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(markdown_renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main, "now_taipei", lambda: datetime(2026, 12, 9, 7, 20, tzinfo=TAIPEI_TZ))
    return tmp_path


def _rss_settings():
    return replace(load_settings(), rss_sources={
        "feeds": [{"name": f"feed-{i}", "url": f"https://feed.example/{i}"} for i in range(8)],
        "deduplication": {"lookback_hours": 36},
    })


def _mock_http(monkeypatch, module, handler):
    client = httpx.Client
    monkeypatch.setattr(module.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler)))


def _feed(*entries):
    return '<?xml version="1.0"?><rss version="2.0"><channel><title>test</title>' + "".join(entries) + "</channel></rss>"


def _entry(title, published):
    return (
        f"<item><title>{title}</title><link>https://articles.example/{title}</link>"
        "<description>Fed issues rate guidance.</description>"
        f"<pubDate>{published}</pubDate></item>"
    )


def _market(settings, mode, trade_date_tst):
    return market_data.build_mock_snapshot(settings, trade_date_tst, mode)


@pytest.mark.parametrize("mode,succeeded,unassessable", [
    ("premarket", 0, False), ("postmarket", 5, False), ("premarket", 0, True),
])
def test_rss_outage_health_is_disclosed_across_all_outputs(
    mode, succeeded, unassessable, report_root, monkeypatch,
):
    settings = _rss_settings()
    monkeypatch.setattr(main, "load_settings", lambda: settings)

    def collect(settings, mode, trade_date_tst):
        snapshot = _market(settings, mode, trade_date_tst)
        if unassessable:
            snapshot.data_status = "UNASSESSABLE"
        return snapshot

    monkeypatch.setattr(main, "collect_market_snapshot", collect)
    _mock_http(monkeypatch, news_rss, lambda request: (
        httpx.Response(200, text=_feed()) if int(request.url.path[1:]) < succeeded
        else httpx.Response(503)
    ))
    payload_path = report_root / "notification.json"
    assert main.main(["--mode", mode, "--date", DAY, "--skip-notify", "--notification-payload", str(payload_path)]) == 0
    payload = NotificationPayload.model_validate_json(payload_path.read_bytes())
    health = payload.snapshot.rss_health
    assert health.status == ("PARTIAL" if succeeded else "FAILED")
    assert health.total_feeds == 8 and health.succeeded_feeds == succeeded
    assert len(health.failed_feeds) == 8 - succeeded
    assert bool(health.last_success_at) == bool(succeeded)
    assert payload.snapshot.data_status == ("UNASSESSABLE" if unassessable else "DEGRADED")
    assert "RSS 新聞抓取異常" in payload.snapshot.data_gaps[0]
    markdown = (report_root / payload.relative_report_path).read_text(encoding="utf-8")
    discord = str(webhooks.build_discord_payload(payload.run_meta, payload.snapshot, payload.report))
    telegram = webhooks.build_telegram_message(payload.run_meta, payload.snapshot, payload.report)
    for rendered in (markdown, discord, telegram):
        assert "RSS 來源健康" in rendered and health.status in rendered
        assert "RSS 新聞抓取異常" in rendered and "feed-7" in rendered
        assert "全部來源正常" not in rendered


@pytest.mark.parametrize("mode,cutoff_utc", [("premarket", "00:45"), ("postmarket", "08:25")])
def test_historical_cli_uses_taipei_cutoff_and_accepts_empty_healthy_feeds(mode, cutoff_utc, report_root, monkeypatch):
    settings = _rss_settings()
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_market_snapshot", _market)
    source = _feed(
        _entry("exact-cutoff", f"Mon, 07 Dec 2026 {cutoff_utc}:00 GMT"),
        _entry("after-cutoff", f"Mon, 07 Dec 2026 {cutoff_utc}:01 GMT"),
        _entry("later-calendar-day", "Tue, 08 Dec 2026 00:30:00 GMT"),
        _entry("too-old", "Fri, 04 Dec 2026 23:00:00 GMT"),
        _entry("undated", "unknown"),
    )
    _mock_http(monkeypatch, news_rss, lambda request: httpx.Response(
        200, text=source if request.url.path == "/0" else _feed(),
    ))
    collected_titles = []
    run_team = main.run_rule_based_daily_team

    def collect_titles(settings, meta, snapshot, news, budget):
        collected_titles.extend(item.title for item in news)
        return run_team(settings, meta, snapshot, news, budget)

    monkeypatch.setattr(main, "run_rule_based_daily_team", collect_titles)
    assert main.main(["--mode", mode, "--date", DAY, "--skip-notify"]) == 0
    markdown = markdown_renderer.report_output_path(DAY, mode).read_text(encoding="utf-8")
    assert "HEALTHY｜成功 8/8 路" in markdown
    assert collected_titles == ["exact-cutoff"]
    assert ("exact-cutoff" in markdown) == (mode == "premarket")
    for excluded in ("after-cutoff", "later-calendar-day", "too-old", "undated"):
        assert excluded not in markdown


def test_invalid_rss_response_is_not_counted_as_a_healthy_empty_feed(monkeypatch):
    settings = _rss_settings()
    _mock_http(monkeypatch, news_rss, lambda request: httpx.Response(
        200, text="<html>maintenance</html>" if request.url.path == "/0" else _feed(),
    ))
    collection = news_rss.collect_rss_news(settings)
    assert not collection.news
    assert collection.health.status == "PARTIAL"
    assert collection.health.failed_feeds == ["feed-0"]


def test_pipeline_reserves_time_to_archive_after_adk_exhausts_total_budget(report_root, monkeypatch):
    settings = replace(_rss_settings(), gemini_api_key="offline", pipeline_total_deadline_seconds=1.0,
                       pipeline_fallback_reserve_seconds=0.7)
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_market_snapshot", _market)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])
    monkeypatch.setattr(daily_team, "_ADK_ATTEMPT_TIMEOUT_SECONDS", 2.0)
    attempts = []

    async def slow_attempt(**kwargs):
        attempts.append(kwargs["attempt_idx"])
        await asyncio.Future()

    monkeypatch.setattr(daily_team, "_run_daily_adk_once", slow_attempt)
    assert main.main(["--date", DAY, "--skip-notify"]) == 0
    report = markdown_renderer.report_output_path(DAY).read_text(encoding="utf-8")
    assert attempts == [1]
    assert main.DEADLINE_REASON in report and "yfinancial:llm_degraded" in report
    assert "三套預算內投資策略（研究試算）" in report


def test_pipeline_does_not_wait_for_a_stuck_market_collector(report_root, monkeypatch):
    settings = replace(_rss_settings(), pipeline_total_deadline_seconds=1.0, pipeline_fallback_reserve_seconds=0.8)
    started, released, finished = Event(), Event(), Event()
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])

    def slow_market(settings, mode, trade_date_tst):
        started.set()
        released.wait(5)
        finished.set()
        return _market(settings, mode, trade_date_tst)

    monkeypatch.setattr(main, "collect_market_snapshot", slow_market)
    try:
        assert main.main(["--date", DAY, "--skip-notify"]) == 0
        assert started.is_set() and not finished.is_set()
        report = markdown_renderer.report_output_path(DAY).read_text(encoding="utf-8")
        assert main.DEADLINE_REASON in report and "資料不足／不可評估" in report
    finally:
        released.set()
        assert finished.wait(2)


@pytest.mark.parametrize("stall", ["create_session", "get_session", "finalize"])
def test_adk_attempt_timeout_covers_session_lifecycle(monkeypatch, stall):
    settings = replace(_rss_settings(), gemini_api_key="offline")
    run_meta = RunMetadata(run_id="session-deadline", trade_date_tst=DAY, generated_at_tst=DAY + " 07:20")
    snapshot = _market(settings, "premarket", DAY)
    expected = daily_team.run_rule_based_daily_team(settings, run_meta, snapshot, [])
    real_attempt = daily_team._run_daily_adk_once
    session_calls = []
    attempts = []
    released = Event()

    class StalledSessions:
        async def create_session(self, **kwargs):
            if stall == "create_session":
                session_calls.append(stall)
                await asyncio.Future()
            return type("Session", (), {"id": "test", "state": {}})()

        async def get_session(self, **kwargs):
            if stall == "finalize":
                return type("Session", (), {"state": {}})()
            session_calls.append(stall)
            await asyncio.Future()

    class EmptyRunner:
        def __init__(self, **kwargs):
            pass

        async def run_async(self, **kwargs):
            for event in ():
                yield event

    async def attempt(**kwargs):
        attempts.append(kwargs["attempt_idx"])
        return await real_attempt(**kwargs) if attempts == [1] else expected

    def finalize(**kwargs):
        session_calls.append("finalize")
        released.wait(5)
        return expected

    monkeypatch.setattr(daily_team, "build_daily_adk_agent", lambda *args: None)
    monkeypatch.setattr(daily_team, "InMemorySessionService", StalledSessions)
    monkeypatch.setattr(daily_team, "Runner", EmptyRunner)
    monkeypatch.setattr(daily_team, "_finalize_daily_outputs", finalize)
    monkeypatch.setattr(daily_team, "_run_daily_adk_once", attempt)
    monkeypatch.setattr(daily_team, "_ADK_ATTEMPT_TIMEOUT_SECONDS", 0.25)
    monkeypatch.setattr(daily_team, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    try:
        result = asyncio.run(daily_team.run_adk_daily_team(settings, run_meta, snapshot, [], deadline=time.monotonic() + 2))
    finally:
        released.set()
    assert result is expected and attempts == [1, 2] and session_calls == [stall]


def test_retry_delay_cannot_consume_report_reserve(monkeypatch):
    settings = replace(_rss_settings(), gemini_api_key="offline")
    meta = RunMetadata(run_id="backoff", trade_date_tst=DAY, generated_at_tst=DAY + " 07:20")
    attempts = []

    async def attempt(**kwargs):
        attempts.append(kwargs["attempt_idx"])
        raise TimeoutError

    monkeypatch.setattr(daily_team, "_run_daily_adk_once", attempt)
    monkeypatch.setattr(daily_team, "_RETRY_BACKOFF_SECONDS", (20.0,))
    with pytest.raises(main.PipelineDeadlineExceeded):
        asyncio.run(daily_team.run_adk_daily_team(
            settings, meta, _market(settings, "premarket", DAY), [], deadline=time.monotonic() + 2,
        ))
    assert attempts == [1]


@pytest.mark.parametrize("total,reserve,expected", [
    ("450", "500", 60), ("40", "40", 20), ("40", None, 20), ("40", "30", 30),
])
def test_load_settings_validates_deadline_reserve(total, reserve, expected, monkeypatch, caplog):
    monkeypatch.setenv("PIPELINE_TOTAL_DEADLINE_SECONDS", total)
    if reserve is None:
        monkeypatch.delenv("PIPELINE_FALLBACK_RESERVE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("PIPELINE_FALLBACK_RESERVE_SECONDS", reserve)

    settings = load_settings()

    assert settings.pipeline_total_deadline_seconds == float(total)
    assert settings.pipeline_fallback_reserve_seconds == expected
    warning = "PIPELINE_FALLBACK_RESERVE_SECONDS" in caplog.text
    assert warning is (reserve != "30")
    if warning:
        assert "PIPELINE_TOTAL_DEADLINE_SECONDS" in caplog.text


@pytest.mark.parametrize("statuses", [[400], [401], [403], [404], [429, 503, 204], ["network", 204]])
def test_webhooks_retry_only_temporary_http_and_network_errors(statuses, monkeypatch):
    calls = []

    def reply(request):
        status = statuses[len(calls)]
        calls.append(status)
        if status == "network":
            raise httpx.ConnectError("synthetic failure", request=request)
        return httpx.Response(status)

    _mock_http(monkeypatch, webhooks, reply)
    monkeypatch.setattr(webhooks, "time", type("Clock", (), {"sleep": staticmethod(lambda delay: None)}))
    if len(statuses) == 1:
        with pytest.raises(RuntimeError, match=f"HTTP {statuses[0]}"):
            webhooks._post_with_retry("https://notifications.example", {})
    else:
        webhooks._post_with_retry("https://notifications.example", {})
    assert calls == statuses


def test_two_stage_delivery_uses_archived_sha_and_retries_only_missing_segments(report_root, monkeypatch, capsys):
    settings = replace(
        _rss_settings(), github_repo_url="https://github.example/org/repo",
        discord_webhook_url="https://discord.example/synthetic", telegram_bot_token="synthetic-token",
        telegram_chat_id="synthetic-chat",
    )
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_market_snapshot", _market)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    posts = []
    failure = {"telegram": True}

    def post(url, payload, **kwargs):
        if "embeds" in payload:
            posts.append(("Discord", str(payload)))
        elif "完整報告" in payload["text"]:
            posts.append(("Telegram brief", payload["text"]))
        else:
            posts.append(("Telegram strategy", payload["text"]))
            if failure["telegram"]:
                raise RuntimeError("synthetic example")

    monkeypatch.setattr(webhooks, "_post_with_retry", post)
    payload_path = report_root / "notification.json"
    assert main.main(["--date", DAY, "--skip-notify", "--notification-payload", str(payload_path)]) == 0
    assert posts == []
    assert "synthetic" not in payload_path.read_text(encoding="utf-8")
    journal = report_root / "cache" / "notification-delivery" / f"premarket-{DAY}.sqlite3"
    journal.parent.mkdir(parents=True)
    with closing(sqlite3.connect(journal)) as db, db:
        db.execute("CREATE TABLE delivered (channel TEXT, segment INTEGER, PRIMARY KEY (channel, segment))")
        db.execute("INSERT INTO delivered VALUES ('Discord', 0)")

    args = ["--notify-only", "--notification-payload", str(payload_path), "--report-commit-sha", SHA]
    assert main.main(args) == 1
    assert "::warning title=Notification partial::" in capsys.readouterr().out
    assert [channel for channel, _ in posts] == ["Discord", "Telegram brief", "Telegram strategy"]
    for _, body in posts[:2]:
        assert f"/blob/{SHA}/reports/2026/12/{DAY}-premarket.md" in body
    failure["telegram"] = False
    assert main.main(args) == 0
    assert [channel for channel, _ in posts[3:]] == ["Telegram strategy"]
    assert main.main(args) == 0 and len(posts) == 4
    assert b"synthetic" not in journal.read_bytes()
    report = markdown_renderer.report_output_path(DAY)
    report.write_text("incorrect archived version", encoding="utf-8")
    assert main.main(args) == 1
    assert "::error title=Notification failed::" in capsys.readouterr().out
    assert len(posts) == 4


@pytest.mark.parametrize("archived", [False, True])
def test_same_day_report_revision_resends_and_same_content_retry_skips(archived, report_root, monkeypatch):
    settings = replace(
        _rss_settings(), github_repo_url="https://github.example/org/repo",
        discord_webhook_url="https://discord.example/synthetic", telegram_bot_token="synthetic-token",
        telegram_chat_id="synthetic-chat",
    )
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_market_snapshot", _market)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])
    render = main.render_premarket_markdown
    footer = ""
    monkeypatch.setattr(main, "render_premarket_markdown", lambda *args: render(*args) + footer)
    posts = []
    monkeypatch.setattr(webhooks, "_post_with_retry", lambda url, payload, **kwargs: posts.append(payload))

    def publish(archive_sha):
        args = ["--date", DAY, "--force"]
        if archived:
            payload_args = ["--notification-payload", str(report_root / "notification.json")]
            assert main.main([*args, "--skip-notify", *payload_args]) == 0
            args = ["--notify-only", *payload_args, "--report-commit-sha", archive_sha]
        assert main.main(args) == 0

    publish(SHA)
    original = posts.copy()
    assert len(original) == 3
    publish("b" * 40)
    assert posts == original

    # Change the archived report without changing the notification summaries.
    footer = "\n同日修訂的附錄\n"
    publish(SHA)
    assert posts == original * 2
    publish(SHA)
    assert posts == original * 2


@pytest.mark.parametrize("configured,dry_run,expected", [(False, False, "skipped"), (True, True, "skipped"),
                                                          (True, False, "failed")])
def test_notification_status_for_absent_dry_run_and_total_failure(configured, dry_run, expected, tmp_path, monkeypatch):
    settings = replace(_rss_settings(), discord_webhook_url="https://discord.example/example" if configured else "")
    meta = RunMetadata(run_id="status", trade_date_tst=DAY, generated_at_tst=DAY + " 07:20")
    snapshot = _market(settings, "premarket", DAY)
    report = daily_team.run_rule_based_daily_team(settings, meta, snapshot, []).report
    posts = []

    def fail(*args, **kwargs):
        posts.append(1)
        raise RuntimeError

    monkeypatch.setattr(webhooks, "_post_with_retry", fail)
    result = webhooks.send_notifications(settings, meta, snapshot, report, "report.md",
                                         dry_run=dry_run, delivery_dir=tmp_path)
    assert result.status == expected
    assert len(posts) == int(expected == "failed")


@pytest.mark.parametrize("mode", ["premarket", "postmarket"])
def test_workflow_security_and_archive_dependencies(mode):
    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / f"{mode}.yml"
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert "schedule" not in workflow["on"]
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"force", "mock", "budget", "date", "dry_run", "ignore_holiday"}
    assert workflow["permissions"] == {} and workflow["env"]["PYTHONUTF8"] == "1"
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    assert f"financial-report-{mode}" in workflow["concurrency"]["group"]
    jobs = workflow["jobs"]
    assert set(jobs) == {"generate", "archive", "notify"}
    assert jobs["archive"]["needs"] == "generate" and jobs["notify"]["needs"] == ["generate", "archive"]
    assert jobs["archive"]["concurrency"] == {"group": "financial-report-writer", "cancel-in-progress": "false"}
    assert "needs.archive.result == 'success'" in jobs["notify"]["if"]
    assert "inputs.mock != true" in jobs["archive"]["if"] and "inputs.dry_run != true" in jobs["archive"]["if"]
    permitted_actions = {
        "actions/checkout": "3d3c42e5aac5ba805825da76410c181273ba90b1",
        "actions/setup-python": "6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        "actions/upload-artifact": "cf430e030ddbb5b0abf93d22962f4752f3646cd9",
        "actions/download-artifact": "9000827ccba6bdab643e8b6fd33ac0654aef8333",
        "actions/cache/restore": "55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
        "actions/cache/save": "55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
    }
    for name, job in jobs.items():
        assert job["permissions"] == {"contents": "write" if name == "archive" else "read"}
        for step in job["steps"]:
            if "uses" in step:
                action, sha = step["uses"].split("@")
                assert permitted_actions[action] == sha
                if action == "actions/checkout" and name != "archive":
                    assert step["with"]["persist-credentials"] == "false"
            env = step.get("env", {})
            assert ("DISCORD_WEBHOOK_URL" in env or "TELEGRAM_BOT_TOKEN" in env) == (
                name == "notify" and step.get("name") == "Send archived report"
            )
    archiving = next(step["run"] for step in jobs["archive"]["steps"] if step.get("id") == "push")
    assert "--skip-existing-final" in archiving
    assert archiving.index("git push") < archiving.index("echo \"commit_sha=")


def test_archive_bundle_keeps_other_job_history_and_only_copies_whitelisted_files(report_root, monkeypatch):
    monkeypatch.chdir(report_root)
    settings = _rss_settings()
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_market_snapshot", _market)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])
    bundle = report_root / "bundle"
    assert main.main(["--date", DAY, "--skip-notify", "--notification-payload", str(bundle / "notification.json")]) == 0
    history_path = archive_bundle.HISTORY_PATH
    history_path.parent.mkdir()
    history_path.write_text(json.dumps({DAY: {"institutional": {"net": 3}}}), encoding="utf-8")

    def baseline(arguments, **kwargs):
        assert arguments == ["git", "show", "HEAD:state/tw_chips_history.json"]
        return "{}"

    monkeypatch.setattr(subprocess, "check_output", baseline)
    report = archive_bundle.prepare_bundle(bundle)
    archived = report.read_text(encoding="utf-8")
    report.unlink()
    history_path.write_text(json.dumps({DAY: {"futures": {"net": 12}}, "2026-12-08": {"futures": {"net": 4}}}),
                            encoding="utf-8")
    (bundle / "unlisted.txt").write_text("will stay in artifact", encoding="utf-8")
    assert archive_bundle.apply_bundle(bundle) == report
    assert report.read_text(encoding="utf-8") == archived
    assert json.loads(history_path.read_text(encoding="utf-8")) == {
        DAY: {"futures": {"net": 12}, "institutional": {"net": 3}}, "2026-12-08": {"futures": {"net": 4}},
    }
    assert not Path("unlisted.txt").exists()


def test_archive_bundle_skip_existing_final_protects_completed_reports(report_root, monkeypatch):
    monkeypatch.chdir(report_root)
    settings = _rss_settings()
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    monkeypatch.setattr(main, "collect_market_snapshot", _market)
    monkeypatch.setattr(main, "collect_rss_news", lambda settings: [])
    bundle = report_root / "bundle"
    assert main.main(["--date", DAY, "--skip-notify", "--notification-payload", str(bundle / "notification.json")]) == 0
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "{}")
    report = archive_bundle.prepare_bundle(bundle)

    # 1) 已有正式日报：skip_existing_final=True 时跳过覆盖，不改报告也不写历史delta
    existing_final = "# 台股盤前美股連動早報｜2026-12-07\n正式版內容\n"
    report.write_text(existing_final, encoding="utf-8")
    assert archive_bundle.apply_bundle(bundle, skip_existing_final=True) is None
    assert report.read_text(encoding="utf-8") == existing_final

    # 2) 已有不可评估旧档（无注释标记）：允许覆盖升级
    report.write_text("# 台股盤前美股連動早報｜2026-12-07\n\n> **資料狀態與動盪評估**｜資料不足／不可評估\n", encoding="utf-8")
    assert archive_bundle.apply_bundle(bundle, skip_existing_final=True) == report
    assert "正式版內容" not in report.read_text(encoding="utf-8")

    # 3) 已有 LLM 降级报告：允许覆盖升级
    report.write_text(f"{archive_bundle.LLM_DEGRADED_MARKER}\n# 降級版\n", encoding="utf-8")
    assert archive_bundle.apply_bundle(bundle, skip_existing_final=True) == report

    # 4) force 模式（skip_existing_final=False）：允许覆盖正式日报
    report.write_text(existing_final, encoding="utf-8")
    assert archive_bundle.apply_bundle(bundle, skip_existing_final=False) == report
    assert report.read_text(encoding="utf-8") != existing_final
