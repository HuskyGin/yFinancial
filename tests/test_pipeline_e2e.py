"""End-to-end tests for Google ADK wiring, mock premarket pipeline, and webhooks."""

import asyncio
import json
from pathlib import Path

import pytest

from src.agents.premarket_team import build_premarket_adk_agent, run_mock_premarket_team
from src.collectors.market_data import build_mock_snapshot
from src.collectors.news_rss import build_mock_news
from src.config_loader import load_settings
from src.main import run_premarket
from src.publishers.markdown_renderer import render_premarket_markdown
from src.publishers.webhooks import build_discord_payload, build_telegram_message
from src.schemas.market import RunMetadata
from src.schemas.reports import DailyReportSchema, USLinkageOutput


def test_adk_premarket_sequential_agent_wiring():
    settings = load_settings()
    pipeline = build_premarket_adk_agent(settings)

    assert pipeline.name == "PremarketDailyReportPipeline"
    assert len(pipeline.sub_agents) == 2
    a1, a5 = pipeline.sub_agents
    assert a1.name == "USLinkageAnalyst"
    assert a1.output_key == "us_linkage"
    assert a1.output_schema is USLinkageOutput
    assert a5.name == "ChiefStrategist"
    assert a5.output_key == "draft_report"
    assert a5.output_schema is DailyReportSchema


def test_mock_render_and_webhook_payloads():
    settings = load_settings()
    trade_date = "2026-12-07"
    run_meta = RunMetadata(
        run_id="test-run",
        mode="premarket",
        trade_date_tst=trade_date,
        generated_at_tst=f"{trade_date} 07:25",
        is_mock=True,
    )
    snapshot = build_mock_snapshot(settings, trade_date)
    news = build_mock_news(trade_date)
    us_linkage, report = run_mock_premarket_team(run_meta, snapshot, news)

    md = render_premarket_markdown(run_meta, snapshot, us_linkage, report, news)
    assert f"台股盤前美股連動早報｜{trade_date}" in md
    assert "TSM" in md
    assert "基準情境 (Base)" in md
    assert "免責聲明" in md

    discord = build_discord_payload(run_meta, snapshot, report, "https://github.com/u/r/blob/main/reports/test.md")
    assert len(discord["embeds"]) == 1
    discord_fields = {field["name"]: field["value"] for field in discord["embeds"][0]["fields"]}
    assert "2026-12-04" in discord_fields["資料日期"]
    assert discord_fields["資料缺口"] == "無"

    tg = build_telegram_message(run_meta, snapshot, report, "https://github.com/u/r/blob/main/reports/test.md")
    assert len(tg) <= 3900
    assert "費半 SOX" in tg
    assert "TSM ADR" in tg


def test_e2e_mock_pipeline_and_idempotency(tmp_path: Path, monkeypatch):
    # Redirect reports output directory into tmp_path so tests never pollute repo
    import src.publishers.markdown_renderer as renderer

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)

    rec1 = asyncio.run(
        run_premarket(trade_date_str="2026-12-07", mock=True, dry_run=False, force=False)
    )
    assert rec1.skipped_idempotent is False
    out_file = Path(rec1.markdown_path)
    assert out_file.exists()
    content = out_file.read_text(encoding="utf-8")
    assert "台股盤前美股連動早報｜2026-12-07" in content

    # Second run without --force must skip idempotently
    rec2 = asyncio.run(
        run_premarket(trade_date_str="2026-12-07", mock=True, dry_run=False, force=False)
    )
    assert rec2.skipped_idempotent is True


def test_adk_daily_parallel_agent_wiring():
    from google.adk.agents import ParallelAgent

    from src.agents.daily_team import build_daily_adk_agent
    from src.schemas.reports import SupplyChainOutput, TWChipsOutput
    from src.schemas.strategy import A8BudgetStrategyDraft

    settings = load_settings()
    team = build_daily_adk_agent(settings, mode="postmarket")
    research, strategist, planner = team.sub_agents
    assert isinstance(research, ParallelAgent)
    assert [agent.name for agent in research.sub_agents] == [
        "USLinkageAnalyst", "TWChipsAnalyst", "AISupplyChainAnalyst",
    ]
    assert [agent.output_schema for agent in research.sub_agents] == [
        USLinkageOutput, TWChipsOutput, SupplyChainOutput,
    ]
    assert (strategist.name, planner.name) == ("ChiefStrategist", "BudgetStrategyPlanner")
    assert strategist.output_schema is DailyReportSchema
    assert planner.output_schema is A8BudgetStrategyDraft
    assert "{allowed_universe_json}" in planner.instruction
    assert "f1_trend_chips 0–30" in planner.instruction
    assert "f4_risk_reward 0–20" in planner.instruction
    assert "信用籌碼" in planner.instruction
    assert "隔日三情境" in strategist.instruction
    serial = build_daily_adk_agent(settings, use_parallel=False)
    assert [agent.name for agent in serial.sub_agents] == [
        "USLinkageAnalyst", "TWChipsAnalyst", "AISupplyChainAnalyst", "ChiefStrategist", "BudgetStrategyPlanner",
    ]


def test_all_adk_output_schemas_compatible_with_genai_t_schema():
    from google.genai._transformers import t_schema

    from src.agents.daily_team import build_daily_adk_agent
    from src.schemas.strategy import BudgetStrategyBlueprint

    settings = load_settings()
    research, strategist, planner = build_daily_adk_agent(settings).sub_agents
    agents = [*research.sub_agents, strategist, planner, *build_premarket_adk_agent(settings).sub_agents]
    agent_schemas = {agent.output_schema for agent in agents}
    for cls in agent_schemas | {BudgetStrategyBlueprint}:
        assert t_schema(None, cls) is not None
        schema = json.dumps(cls.model_json_schema())
        assert '"exclusiveMinimum":' not in schema and '"exclusiveMaximum":' not in schema, cls.__name__
    for cls in agent_schemas:
        schema = json.dumps(cls.model_json_schema())
        assert '"additionalProperties":' not in schema, cls.__name__


@pytest.mark.parametrize("failed_agent", [None, "BudgetStrategyPlanner", "ChiefStrategist"])
def test_daily_adk_preserves_research_and_validates_a8(monkeypatch, caplog, failed_agent):
    from google.adk.models import LlmResponse
    from google.genai import types

    from src.agents import daily_team

    settings = load_settings()
    trade_date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, trade_date, mode="postmarket")
    meta = RunMetadata(
        run_id="a8", mode="postmarket", trade_date_tst=trade_date, generated_at_tst=f"{trade_date} 15:20",
    )
    expected = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    blueprint = daily_team._rule_blueprint(settings, meta, snapshot, expected.report).model_dump()
    blueprint["overall_stance"] = "觀察 AI 族群量價變化"
    blueprint["strategies"][0]["feasibility"]["total_score"] -= 1
    draft = expected.report.model_copy(update={
        "regime_label": "  AI 融資焦慮衝擊  ", "tsi_score": 99, "alert_level": "L4",
    })
    outputs = {
        "USLinkageAnalyst": expected.us_linkage, "TWChipsAnalyst": expected.tw_chips,
        "AISupplyChainAnalyst": expected.supply_chain, "ChiefStrategist": draft,
    }
    build = daily_team.build_daily_adk_agent

    def reply(callback_context, llm_request):
        name = callback_context.agent_name
        if name == failed_agent:
            return LlmResponse(error_code="MAX_TOKENS", error_message="private model response")
        if name == "BudgetStrategyPlanner":
            body = json.dumps(blueprint)
        else:
            body = outputs[name].model_dump_json()
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=body)]))

    def build_with_fixture(*args):
        team = build(*args)
        research, strategist, planner = team.sub_agents
        for agent in [*research.sub_agents, strategist, planner]:
            agent.before_model_callback = reply
        return team

    monkeypatch.setattr(daily_team, "build_daily_adk_agent", build_with_fixture)
    run = daily_team._run_daily_adk_once(
        settings, meta, snapshot, [], settings.flash_model, settings.pro_model, True, 1, None,
    )
    if failed_agent == "ChiefStrategist":
        with pytest.raises(RuntimeError, match="ChiefStrategist.*MAX_TOKENS"):
            asyncio.run(run)
        return

    result = asyncio.run(run)
    assert result.us_linkage == expected.us_linkage
    assert result.tw_chips == expected.tw_chips
    assert result.supply_chain == expected.supply_chain
    assert result.report.regime_label == "AI 融資焦慮衝擊"
    assert result.report.tsi_score == snapshot.baseline_tsi_score
    assert result.report.alert_level == snapshot.baseline_alert_level
    if failed_agent:
        assert result.strategy_output.overall_stance == expected.strategy_output.overall_stance
        assert "RuntimeError" in caplog.text and "MAX_TOKENS" in caplog.text
        assert "private model response" not in caplog.text
    else:
        assert result.strategy_output.overall_stance == blueprint["overall_stance"]
        score = result.strategy_output.plans[0].blueprint.feasibility
        assert score.total_score == score.component_sum()


def test_postmarket_mock_e2e_and_dual_webhook(tmp_path, monkeypatch):
    import src.main as main_module
    import src.publishers.markdown_renderer as renderer
    from src.publishers.webhooks import build_telegram_messages

    monkeypatch.setattr(renderer, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    captured = {}

    def capture(**kwargs):
        captured.update(kwargs)
        return False, False, []

    monkeypatch.setattr(main_module, "send_notifications", capture)
    record = asyncio.run(main_module.run_postmarket(trade_date_str="2026-12-07", mock=True))
    content = Path(record.markdown_path).read_text(encoding="utf-8")
    assert Path(record.markdown_path).name == "2026-12-07-postmarket.md"
    for heading in ("台股盤後覆盤與籌碼策略日報", "台股籌碼透視", "台股 AI 供應鏈", "MOPS 焦點重訊", "隔日三情境劇本"):
        assert heading in content
    assert content.count("#### 小資 3 萬") == content.count("#### 中額 20 萬") == content.count("#### 大額 100 萬") == 3
    assert "現金保留" in content and "停損情境估計回撤" in content
    assert len(captured["snapshot"].tw_market.ai_supply_chain) == 15
    assert len(captured["snapshot"].tw_market.core_etfs) == 5

    # Exercise the guards with model text far longer than a normal report.
    report = captured["report"]
    report.one_line_us_summary = "🧭" * 3000
    report.key_conflict_or_watchpoint = "變" * 3000
    report.scenarios[0].expected_behavior = "長" * 3000
    for plan in captured["strategy_output"].plans:
        plan.blueprint.stop_loss_discipline = "🟡" * 1500
    payload = build_discord_payload(
        captured["run_meta"], captured["snapshot"], report, strategy_output=captured["strategy_output"],
    )
    assert len(payload["embeds"]) == 2
    assert "盤後日報" in payload["embeds"][0]["title"]
    assert "外資台指期" in payload["embeds"][0]["fields"][1]["value"]
    assert len(payload["embeds"][1]["fields"]) == 3
    for field in payload["embeds"][1]["fields"]:
        assert all(f"（{amount} 元）" in field["value"] for amount in ("30,000", "200,000", "1,000,000"))
    total = 0
    for embed in payload["embeds"]:
        assert len(embed["title"]) <= 256
        total += len(embed["title"]) + len(embed.get("footer", {}).get("text", ""))
        for field in embed["fields"]:
            assert len(field["value"]) <= 1024
            total += len(field["name"]) + len(field["value"])
    assert total <= 5800
    messages = build_telegram_messages(
        captured["run_meta"], captured["snapshot"], report, strategy_output=captured["strategy_output"],
    )
    assert len(messages) == 2
    assert all(len(text.encode("utf-16-le")) // 2 <= 3900 for text in messages)
    assert messages[1].count("100 萬") == 3


def test_custom_budget_tier_cli_and_expansion(monkeypatch):
    import src.main as main_module

    captured = {}

    def capture(**kwargs):
        captured.update(kwargs)
        return False, False, []

    monkeypatch.setattr(main_module, "send_notifications", capture)
    assert main_module.main([
        "--mode", "postmarket", "--mock", "--dry-run", "--ignore-holiday",
        "--date", "2026-12-07", "--budget", "80000",
    ]) == 0
    assert captured["dry_run"]
    for plan in captured["strategy_output"].plans:
        assert [(t.tier_key, t.budget_twd) for t in plan.tiers] == [
            ("tier_30k", 30_000), ("tier_200k", 200_000), ("tier_1000k", 1_000_000), ("custom", 80_000),
        ]


@pytest.fixture
def offline_a6(monkeypatch):
    from src.agents import daily_team, fact_check_loop

    async def audit(*args, **kwargs):
        return await fact_check_loop.run_fact_check_loop(*args, **{**kwargs, "enable_llm": False})

    monkeypatch.setattr(daily_team, "run_fact_check_loop", audit)


def test_daily_retries_use_serial_fallback_models(monkeypatch, offline_a6):
    from dataclasses import replace

    from src.agents import daily_team

    settings = replace(load_settings(), gemini_api_key="offline")
    trade_date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, trade_date)
    meta = RunMetadata(run_id="retry", trade_date_tst=trade_date, generated_at_tst=f"{trade_date} 07:20")
    expected = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    attempts = []

    async def run_once(**kwargs):
        attempts.append((kwargs["flash_model"], kwargs["pro_model"], kwargs["use_parallel"]))
        if len(attempts) < 4:
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return expected

    monkeypatch.setattr(daily_team, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(daily_team, "_run_daily_adk_once", run_once)
    assert asyncio.run(daily_team.run_adk_daily_team(settings, meta, snapshot, [])) is expected
    assert attempts == [
        (settings.flash_model, settings.pro_model, True),
        ("gemini-3.5-flash", "gemini-3.5-flash", False),
        ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", False),
        ("gemini-3.6-flash", "gemini-3.1-flash-lite", False),
    ]


def test_daily_compact_state_reduces_payload_without_losing_core_fields():
    from src.agents import daily_team
    from src.schemas.market import NewsItem

    settings = load_settings()
    trade_date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, trade_date, mode="postmarket")
    meta = RunMetadata(
        run_id="compact", mode="postmarket", trade_date_tst=trade_date, generated_at_tst=f"{trade_date} 15:20",
    )
    long_news = [
        NewsItem(
            source_id=f"N{i:03d}",
            title=f"AI 伺服器供應鏈重點快訊 #{i}",
            url=f"https://example.com/very/long/path/article-{i}?utm_source=rss&tracking=1234567890",
            source_name="TestFeed",
            tier=1,
            category="tech",
            published_at_tst=f"{trade_date} 14:{i:02d}",
            summary="A" * 300,
            matched_keywords=["TSM", "NVDA"],
        )
        for i in range(1, 20)
    ]
    raw_snapshot_size = len(snapshot.model_dump_json())
    raw_news_size = len(json.dumps([n.model_dump() for n in long_news], ensure_ascii=False))

    state, priced = daily_team._build_initial_daily_state(settings, meta, snapshot, long_news, None)
    assert priced
    assert len(state["market_snapshot_json"]) < raw_snapshot_size * 0.8
    assert len(state["news_bundle_json"]) < raw_news_size * 0.5

    compact_snap = json.loads(state["market_snapshot_json"])
    assert "TSM" in compact_snap["us_tech_bellwethers"]
    assert "prev_close" not in compact_snap["us_tech_bellwethers"]["TSM"]
    assert "institutional" in compact_snap["tw_market"]

    compact_news = json.loads(state["news_bundle_json"])
    assert len(compact_news) == daily_team._MAX_PROMPT_NEWS_ITEMS
    assert all("url" not in item for item in compact_news)
    assert all(len(item["summary"]) <= daily_team._MAX_PROMPT_NEWS_SUMMARY_CHARS for item in compact_news)


def test_daily_adk_per_agent_checkpoint_resumes_without_rerunning_completed_agents(monkeypatch, offline_a6):
    from dataclasses import replace
    from google.adk.models import LlmResponse
    from google.genai import types

    from src.agents import daily_team

    settings = replace(load_settings(), gemini_api_key="offline")
    trade_date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, trade_date, mode="postmarket")
    meta = RunMetadata(
        run_id="ckpt", mode="postmarket", trade_date_tst=trade_date, generated_at_tst=f"{trade_date} 15:20",
    )
    expected = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    blueprint = daily_team._rule_blueprint(settings, meta, snapshot, expected.report).model_dump()
    blueprint["overall_stance"] = "單 Agent 斷點續跑成功"
    outputs = {
        "USLinkageAnalyst": expected.us_linkage.model_dump_json(),
        "TWChipsAnalyst": expected.tw_chips.model_dump_json(),
        "AISupplyChainAnalyst": expected.supply_chain.model_dump_json(),
        "ChiefStrategist": expected.report.model_dump_json(),
        "BudgetStrategyPlanner": json.dumps(blueprint, ensure_ascii=False),
    }

    call_counts: dict[str, int] = {}
    orig_build = daily_team.build_daily_adk_agent

    def reply(callback_context, llm_request):
        name = callback_context.agent_name
        call_counts[name] = call_counts.get(name, 0) + 1
        # First attempt: A3 fails with 503 after A1/A2 succeed.
        if name == "AISupplyChainAnalyst" and call_counts[name] == 1:
            raise RuntimeError("503 UNAVAILABLE")
        # Second attempt: A8 fails with 429 after A3/A5 succeed.
        if name == "BudgetStrategyPlanner" and call_counts[name] == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=outputs[name])]))

    def build_with_fixture(*args, **kwargs):
        team = orig_build(*args, **kwargs)
        # Keep first attempt deterministic in serial order so A1/A2 finish before A3 fails.
        for agent in team.sub_agents:
            if hasattr(agent, "sub_agents") and agent.sub_agents:
                for sub in agent.sub_agents:
                    sub.before_model_callback = reply
            else:
                agent.before_model_callback = reply
        return team

    monkeypatch.setattr(daily_team, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(daily_team, "build_daily_adk_agent", build_with_fixture)

    result = asyncio.run(daily_team.run_adk_daily_team(settings, meta, snapshot, []))
    assert result.strategy_output.overall_stance == "單 Agent 斷點續跑成功"
    assert call_counts["USLinkageAnalyst"] == 1
    assert call_counts["TWChipsAnalyst"] == 1
    assert call_counts["AISupplyChainAnalyst"] == 2
    assert call_counts["ChiefStrategist"] == 1
    assert call_counts["BudgetStrategyPlanner"] == 2


def test_daily_adk_a8_exhausted_preserves_a1_to_a5_outputs(monkeypatch, offline_a6):
    from dataclasses import replace
    from google.adk.models import LlmResponse
    from google.genai import types

    from src.agents import daily_team

    settings = replace(load_settings(), gemini_api_key="offline")
    trade_date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, trade_date, mode="postmarket")
    meta = RunMetadata(
        run_id="a8-exhaust", mode="postmarket", trade_date_tst=trade_date, generated_at_tst=f"{trade_date} 15:20",
    )
    expected = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    custom_report = expected.report.model_copy(update={"regime_label": "保留 A5 正式判讀"})
    outputs = {
        "USLinkageAnalyst": expected.us_linkage.model_dump_json(),
        "TWChipsAnalyst": expected.tw_chips.model_dump_json(),
        "AISupplyChainAnalyst": expected.supply_chain.model_dump_json(),
        "ChiefStrategist": custom_report.model_dump_json(),
    }

    call_counts: dict[str, int] = {}
    orig_build = daily_team.build_daily_adk_agent

    def reply(callback_context, llm_request):
        name = callback_context.agent_name
        call_counts[name] = call_counts.get(name, 0) + 1
        if name == "BudgetStrategyPlanner":
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=outputs[name])]))

    def build_with_fixture(*args, **kwargs):
        team = orig_build(*args, **kwargs)
        for agent in team.sub_agents:
            if hasattr(agent, "sub_agents") and agent.sub_agents:
                for sub in agent.sub_agents:
                    sub.before_model_callback = reply
            else:
                agent.before_model_callback = reply
        return team

    monkeypatch.setattr(daily_team, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(daily_team, "build_daily_adk_agent", build_with_fixture)

    result = asyncio.run(daily_team.run_adk_daily_team(settings, meta, snapshot, []))
    assert result.report.regime_label == "保留 A5 正式判讀"
    assert call_counts["USLinkageAnalyst"] == 1
    assert call_counts["TWChipsAnalyst"] == 1
    assert call_counts["AISupplyChainAnalyst"] == 1
    assert call_counts["ChiefStrategist"] == 1
    assert call_counts["BudgetStrategyPlanner"] == 4
    assert any("確定性規則試算" in note for note in result.strategy_output.compliance_notes)


def test_daily_adk_timeout_triggers_retry_and_preserves_checkpoints(monkeypatch, offline_a6):
    from dataclasses import replace

    from src.agents import daily_team

    settings = replace(load_settings(), gemini_api_key="offline")
    trade_date = "2026-12-07"
    snapshot = build_mock_snapshot(settings, trade_date)
    meta = RunMetadata(run_id="timeout", trade_date_tst=trade_date, generated_at_tst=f"{trade_date} 15:20")
    expected = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    tried_pro: list[str] = []

    async def run_once(**kwargs):
        tried_pro.append(kwargs["pro_model"])
        if len(tried_pro) == 1:
            raise TimeoutError("simulated stalled Gemini request")
        return expected

    monkeypatch.setattr(daily_team, "_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(daily_team, "_run_daily_adk_once", run_once)
    assert asyncio.run(daily_team.run_adk_daily_team(settings, meta, snapshot, [])) is expected
    assert tried_pro == [settings.pro_model, "gemini-3.5-flash"]
