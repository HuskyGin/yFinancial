"""A6 确定性核对、离线稽核循环与报告集成。"""

import asyncio
import json
import re
import time
from dataclasses import replace

import pytest
from google.adk.agents import LlmAgent, LoopAgent
from google.adk.models import LlmResponse
from google.genai import types
from google.genai._transformers import t_schema

from src.agents import daily_team, fact_check_loop
from src.calculators import fact_checker
from src.calculators.budget_calculator import expand_budget_strategies
from src.collectors.market_data import build_mock_snapshot
from src.config_loader import load_settings
from src.publishers.markdown_renderer import render_postmarket_markdown, render_premarket_markdown
from src.schemas.market import NewsItem, RunMetadata
from src.schemas.reports import AuditSummary, FactCheckAuditOutput, SemanticAuditIssue


DAY = "2026-12-07"


@pytest.fixture
def case():
    settings = replace(load_settings(), gemini_api_key="offline")
    meta = RunMetadata(run_id="a6-test", trade_date_tst=DAY, generated_at_tst=f"{DAY} 07:20")
    snapshot = build_mock_snapshot(settings, DAY)
    snapshot.us_indices["^SOX"].change_pct = 1.95
    snapshot.us_tech_bellwethers["TSM"].change_pct = 2.24
    snapshot.tsm_adr.premium_pct = 14.2
    snapshot.tw_market.institutional.foreign_net_bn = -120
    snapshot.tw_market.futures.foreign_tx_net_oi = -41200
    outputs = daily_team.run_rule_based_daily_team(settings, meta, snapshot, [])
    assert outputs.audit_summary.status == "DETERMINISTIC_ONLY"
    return settings, meta, snapshot, outputs


@pytest.mark.parametrize(("claim", "errors"), [
    ("費半 +2.50%", 1),
    ("費半受 AI 概念股激勵上漲 +2.50%", 1),
    ("費半在 Fed 決議後上漲 +2.50%", 1),
    ("費半受 ETF 買盤帶動上漲 +2.50%", 1),
    ("費半 +1.98%", 0),
    ("費半 +2.00%", 0),
    ("費半 +1.95%，台積電 ADR +2.24%（溢價 14.2%）", 0),
    ("TSM ADR +2.34%（溢價 14.2%）", 1),
    ("TSM ADR +2.24%（溢價 14.3%）", 1),
    ("TSM ADR +2.24%（折價 14.2%）", 1),
    ("外資賣超 120 億元", 0),
    ("外資現貨賣超 100 億", 1),
    ("外資近 5 日累計賣超 350 億", 0),
    ("外資現貨近5日累計賣超 350 億", 0),
    ("外資台指期淨空單 41,200 口", 0),
    ("外資台指期淨空單 41,300 口", 1),
    ("外資台指期淨空單減少 315 口", 0),
    ("外資台指期未平倉 -41,200 口，上市融資餘額增減 +12.5 億", 0),
    ("費半資料未更新。櫃買 +10%", 0),
    ("費半資料未更新，櫃買 +10%", 0),
    ("費半資料未更新，VIX +10%", 0),
    ("費半偏強，AMD 上漲 +10%", 0),
])
def test_numeric_anchors(case, claim, errors):
    _, _, snapshot, outputs = case
    report = outputs.report.model_copy(update={"key_conflict_or_watchpoint": claim})
    findings = fact_checker.check_report_numerical_accuracy(report, snapshot)
    assert len(findings) == errors
    assert all(item.code == "CRITICAL_NUMERICAL_ERROR" and item.severity == "CRITICAL" for item in findings)


@pytest.mark.parametrize(("claim", "errors"), [
    ("費半下跌約 1.95%", 0),
    ("費半重挫 1.95%", 0),
    ("費半收跌 1.95%", 0),
    ("費半走低 1.95%", 0),
    ("費半重挫 2.50%", 1),
])
def test_unsigned_decline_claims(case, claim, errors):
    _, _, snapshot, outputs = case
    snapshot.us_indices["^SOX"].change_pct = -1.95
    report = outputs.report.model_copy(update={
        "one_line_us_summary": claim,
        "sox_and_ai_analysis": "觀察半導體類股動向。",
        "one_line_tw_opening_bias": "觀察資料更新。",
    })
    findings = fact_checker.check_report_numerical_accuracy(report, snapshot)
    assert [(item.code, item.actual) for item in findings] == [
        ("CRITICAL_NUMERICAL_ERROR", "-2.5"),
    ] * errors


def test_claim_when_snapshot_value_missing(case):
    _, _, snapshot, outputs = case
    snapshot.us_indices["^SOX"].change_pct = None
    report = outputs.report.model_copy(update={
        "one_line_us_summary": "費半 +2.50%", "sox_and_ai_analysis": "費半資料暫缺",
        "one_line_tw_opening_bias": "觀察資料更新",
    })
    findings = fact_checker.check_report_numerical_accuracy(report, snapshot)
    assert [(item.field_path, item.expected) for item in findings] == [("one_line_us_summary", "None")]


@pytest.mark.parametrize(("field", "replacement", "code"), [
    ("total_invested_twd", lambda tier: tier.budget_twd + 1, "BUDGET_OVERSPEND"),
    ("cash_reserve_twd", lambda tier: tier.cash_reserve_twd + 1, "BUDGET_INVARIANT_ERROR"),
    ("total_buy_fee_twd", lambda tier: tier.total_buy_fee_twd + 1, "BUDGET_INVARIANT_ERROR"),
])
def test_budget_tier_totals(case, field, replacement, code):
    settings, meta, snapshot, outputs = case
    strategy = outputs.strategy_output.model_copy(deep=True)
    tier = strategy.plans[0].tiers[0]
    strategy.plans[0].tiers[0] = type(tier).model_construct(
        **{**dict(tier), field: replacement(tier)},
    )
    assert code in {item.code for item in fact_checker.check_budget_strategy_audit(strategy, settings, snapshot, meta)}


def test_penny_change_at_position_level(case):
    settings, meta, snapshot, outputs = case
    strategy = outputs.strategy_output.model_copy(deep=True)
    position = strategy.plans[0].tiers[0].positions[0]
    position.total_cost_twd += 1
    findings = fact_checker.check_budget_strategy_audit(strategy, settings, snapshot, meta)
    assert any(item.code == "BUDGET_INVARIANT_ERROR" and ".positions[" in item.field_path for item in findings)


@pytest.mark.parametrize("term", ["融 資", "權證", "當沖", "期貨", "臺指期"])
def test_strategy_forbidden_instruments(case, term):
    settings, meta, snapshot, outputs = case
    strategy = outputs.strategy_output.model_copy(deep=True)
    strategy.plans[0].blueprint.allocations[0].entry_note = term
    findings = fact_checker.check_budget_strategy_audit(strategy, settings, snapshot, meta)
    assert any(item.code == "FORBIDDEN_INSTRUMENT" and item.field_path.endswith(".entry_note") for item in findings)


@pytest.mark.parametrize("field", ["stop_loss_discipline", "invalidated_if", "core_thesis"])
def test_missing_risk_control(case, field):
    settings, meta, snapshot, outputs = case
    strategy = outputs.strategy_output.model_copy(deep=True)
    setattr(strategy.plans[0].blueprint, field, " \n")
    findings = fact_checker.check_budget_strategy_audit(strategy, settings, snapshot, meta)
    assert any(item.code == "MISSING_RISK_CONTROL" and item.field_path.endswith(field) for item in findings)


@pytest.mark.parametrize("text", ["保 證上漲", "保證獲利", "無腦買進", "目標價上看 2000", "建議買進 ５ 張", "ＡＬＬ ＩＮ"])
def test_report_compliance(case, text):
    _, _, _, outputs = case
    report = outputs.report.model_copy(deep=True)
    report.scenarios[2].expected_behavior = text
    assert [(item.code, item.field_path) for item in fact_checker.check_report_compliance_language(report)] == [
        ("COMPLIANCE_PROMISE", "scenarios[2].expected_behavior"),
    ]
    report.scenarios[2].expected_behavior = "外資台指期未平倉、上市融資餘額及融券張數"
    assert fact_checker.check_report_compliance_language(report) == []


@pytest.mark.parametrize(("text", "blocked"), [
    ("all in", True),
    ("ALL IN", True),
    ("ＡＬＬ ＩＮ", True),
    ("I am all in", True),
    ("全倉 allin", True),
    ("falling", False),
    ("calling", False),
    ("installing", False),
    ("signalling", False),
    ("stalling", False),
    ("overall index", False),
    ("small increase", False),
    ("call in", False),
])
def test_english_compliance_word_boundaries(case, text, blocked):
    settings, meta, snapshot, outputs = case
    report = outputs.report.model_copy(update={"active_risk_summary": text})
    strategy = outputs.strategy_output.model_copy(update={"overall_stance": text})
    report_findings = fact_checker.check_report_compliance_language(report)
    strategy_findings = fact_checker.check_budget_strategy_audit(strategy, settings, snapshot, meta)
    expected = ["COMPLIANCE_PROMISE"] if blocked else []
    assert [item.code for item in report_findings] == expected
    assert [item.code for item in strategy_findings] == expected


def test_dates_citations_and_targeted_fallback(case):
    settings, meta, snapshot, outputs = case
    news = [NewsItem(source_id="N001", title="資料", url="https://example.test", source_name="測試",
                     published_at_tst=f"{DAY} 07:00")]
    report = outputs.report.model_copy(update={
        "trade_date_tst": "2026-12-06",
        "active_risk_summary": "依據（N001）及（N999）觀察盤勢。",
        "key_conflict_or_watchpoint": "建議買入 8 張",
        "cited_source_ids": ["N001", "N999"],
    })
    strategy = outputs.strategy_output.model_copy(update={"mode": "postmarket"})
    safe, safe_strategy, summary = fact_check_loop.run_deterministic_audit(
        settings, meta, snapshot, news, report, strategy,
        fallback_report=outputs.report, fallback_strategy_fn=lambda _: outputs.strategy_output,
    )
    assert safe.trade_date_tst == DAY and safe_strategy == outputs.strategy_output
    assert safe.cited_source_ids == ["N001"] and "（N001）" in safe.active_risk_summary
    assert "N999" not in safe.active_risk_summary
    assert safe.key_conflict_or_watchpoint == outputs.report.key_conflict_or_watchpoint
    assert safe.scenarios == outputs.report.scenarios
    assert summary.status == "DEGRADED_FALLBACK"
    assert {item.code for item in summary.findings} == {"DATE_MISMATCH", "INVALID_SOURCE_ID", "COMPLIANCE_PROMISE"}
    assert not fact_checker.run_deterministic_fact_check(settings, meta, snapshot, news, safe, safe_strategy)


def test_schema_compatible_with_adk(case):
    settings, meta, snapshot, outputs = case
    loop = fact_check_loop.build_fact_check_loop_agent(
        settings, run_meta=meta, snapshot=snapshot, news_bundle=[], strategy_output=outputs.strategy_output,
    )
    assert isinstance(loop, LoopAgent) and loop.max_iterations == 2
    assert [agent.name for agent in loop.sub_agents] == [
        "DeterministicAuditAgent", "FactCheckAuditor", "AuditGateAgent", "ReportReviser",
    ]
    schemas = [FactCheckAuditOutput, SemanticAuditIssue]
    schemas.extend(agent.output_schema for agent in loop.sub_agents if isinstance(agent, LlmAgent))
    for schema in schemas:
        text = json.dumps(schema.model_json_schema())
        assert not any(key in text for key in ("exclusiveMinimum", "exclusiveMaximum", "additionalProperties"))
        assert t_schema(None, schema)


def _stub_audit(monkeypatch, reply):
    build = fact_check_loop.build_fact_check_loop_agent
    calls = []

    def build_offline(*args, **kwargs):
        loop = build(*args, **kwargs)

        def response(callback_context, llm_request):
            name = callback_context.agent_name
            calls.append((name, kwargs["flash_model_override"]))
            text = reply(name)
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))

        for agent in loop.sub_agents:
            if isinstance(agent, LlmAgent):
                agent.before_model_callback = response
        return loop

    monkeypatch.setattr(fact_check_loop, "build_fact_check_loop_agent", build_offline)
    return calls


def _run(case, report, **options):
    settings, meta, snapshot, outputs = case

    def fallback_strategy(clean):
        return expand_budget_strategies(daily_team._rule_blueprint(settings, meta, snapshot, clean), settings, snapshot)

    return asyncio.run(fact_check_loop.run_fact_check_loop(
        settings, meta, snapshot, [], report, options.pop("strategy_output", outputs.strategy_output),
        fallback_report=outputs.report, fallback_strategy_fn=fallback_strategy, **options,
    ))


@pytest.mark.parametrize("route", ["R1", "R2", "persistent", "semantic", "malformed_revision", "budget"])
def test_audit_loop_routes(case, monkeypatch, route):
    _, _, _, outputs = case
    good = outputs.report
    bad = good.model_copy(update={"one_line_us_summary": "費半 +2.50%"})
    rumor = good.model_copy(update={"one_line_us_summary": "公司已決議新增產線。"})
    strategy = outputs.strategy_output.model_copy(deep=True)
    if route == "budget":
        tier = strategy.plans[0].tiers[0]
        tier.total_invested_twd = tier.budget_twd + 1

    def reply(name):
        if name == "ReportReviser":
            if route == "malformed_revision":
                return good.model_copy(update={"scenarios": good.scenarios[:2]}).model_dump_json()
            if route == "persistent":
                return bad.model_dump_json()
            # 修订若篡改元数据或情境顺序，应在复审前锁回。
            return good.model_copy(update={
                "trade_date_tst": "2026-12-06", "mode": "postmarket", "tsi_score": 99,
                "alert_level": "L4", "scenarios": list(reversed(good.scenarios)),
            }).model_dump_json()
        if route == "semantic" and len(calls) == 1:
            return FactCheckAuditOutput(
                passed=False, summary="未查證",
                issues=[SemanticAuditIssue(
                    category="UNVERIFIED_RUMOR_AS_FACT", field_path="one_line_us_summary",
                    excerpt=rumor.one_line_us_summary, reason="未查證傳聞", suggested_fix="改用快照",
                )],
            ).model_dump_json()
        return FactCheckAuditOutput(passed=True, summary="完成").model_dump_json()

    calls = _stub_audit(monkeypatch, reply)
    start = rumor if route == "semantic" else good if route in {"R1", "budget"} else bad
    report, safe_strategy, summary = _run(case, start, strategy_output=strategy)
    expected = {
        "R1": ("PASSED_R1", 1, 0), "R2": ("PASSED_R2", 2, 1),
        "persistent": ("DEGRADED_FALLBACK", 2, 1), "semantic": ("PASSED_R2", 2, 1),
        "malformed_revision": ("DEGRADED_FALLBACK", 1, 1), "budget": ("DEGRADED_FALLBACK", 2, 1),
    }
    status, rounds, revisions = expected[route]
    assert summary.status == status and summary.rounds_executed == rounds
    assert summary.semantic_audit_executed
    assert [name for name, _ in calls].count("ReportReviser") == revisions
    assert report == good
    assert safe_strategy == outputs.strategy_output
    if route == "semantic":
        assert any(item.code == "UNVERIFIED_RUMOR_AS_FACT" for item in summary.findings)
    if status == "DEGRADED_FALLBACK":
        assert summary.remediated_fields and "已降級為原始數據呈現" in summary.badge_text


@pytest.mark.parametrize(("error", "expected_calls"), [(RuntimeError("unavailable"), 1), (RuntimeError("503 UNAVAILABLE"), 2)])
@pytest.mark.parametrize("bad_draft", [False, True])
def test_audit_model_failure(case, monkeypatch, error, expected_calls, bad_draft):
    _, _, _, outputs = case

    def fail(_):
        raise error

    calls = _stub_audit(monkeypatch, fail)
    report = outputs.report
    if bad_draft:
        report = report.model_copy(update={"one_line_us_summary": "保證獲利"})
    clean, strategy, summary = _run(case, report)
    assert clean == outputs.report and strategy == outputs.strategy_output
    assert summary.status == ("DEGRADED_FALLBACK" if bad_draft else "DETERMINISTIC_ONLY")
    assert not summary.semantic_audit_executed
    assert len(calls) == expected_calls


@pytest.mark.parametrize("options", [{"enable_llm": False}, {"deadline": 1}, {"missing_key": True}])
def test_deterministic_only_guards(case, monkeypatch, options):
    settings, meta, snapshot, outputs = case
    calls = _stub_audit(monkeypatch, lambda _: pytest.fail("不应调用模型"))
    options = dict(options)
    if options.pop("missing_key", False):
        case = replace(settings, gemini_api_key=""), meta, snapshot, outputs
    if "deadline" in options:
        options["deadline"] = time.monotonic() + 1
    _, _, summary = _run(case, outputs.report, **options)
    assert not calls and summary.status == "DETERMINISTIC_ONLY"


@pytest.mark.parametrize("status", [None, "PASSED_R1", "PASSED_R2", "DETERMINISTIC_ONLY", "DEGRADED_FALLBACK"])
@pytest.mark.parametrize("mode", ["premarket", "postmarket"])
def test_markdown_badge(case, status, mode):
    _, meta, snapshot, outputs = case
    meta = meta.model_copy(update={"mode": mode})
    summary = None
    if status is not None:
        summary = AuditSummary(
            status=status, badge_text=fact_checker.build_audit_badge_text(status),
            remediated_fields=["scenarios[0].trigger_condition", "N999"],
            semantic_audit_executed=status.startswith("PASSED"),
        )
    options = {"audit_summary": summary} if status is not None else {}
    if mode == "premarket":
        markdown = render_premarket_markdown(
            meta, snapshot, outputs.us_linkage, outputs.report, [], outputs.tw_chips, outputs.supply_chain,
            outputs.strategy_output, **options,
        )
        assert ("Phase 3A" in markdown) == (summary is not None and summary.semantic_audit_executed)
    else:
        markdown = render_postmarket_markdown(
            meta, snapshot, outputs.us_linkage, outputs.tw_chips, outputs.supply_chain, outputs.report,
            outputs.strategy_output, [], **options,
        )
    header = markdown.split("\n##", 1)[0]
    assert ("稽核狀態" in header) == (summary is not None)
    assert ("稽核降級處理" in header) == (status == "DEGRADED_FALLBACK")
    assert not re.search(r"\bN\d{3}\b", header, re.ASCII)
    if summary:
        assert summary.badge_text in header


def test_tw_chips_regression_2026_12_30_and_12_28(case):
    settings, meta, snapshot, outputs = case
    clean_report = outputs.report.model_copy(update={"tw_chips_summary": "", "active_risk_summary": ""})
    # 2026-12-30：表格外資 +224.44 億，內文誤寫 244.44260643 億且同句含「連買 4 個交易日」
    snapshot.tw_market.institutional.foreign_net_bn = 224.44
    snapshot.tw_market.institutional.trust_net_bn = 83.23
    snapshot.tw_market.institutional.dealer_net_bn = 73.43
    snapshot.tw_market.institutional.total_net_bn = 381.10
    chips_1230 = outputs.tw_chips.model_copy(update={
        "institutional_summary": (
            "在 2026-12-29 的交易日中，上市三大法人合計買超 381.0960342 億元。"
            "其中外資買超 244.44260643 億元（呈現連買 4 個交易日），"
            "投信買超 83.22582703 億元（呈現連買 2 個交易日），"
            "自營商買超 73.42760074 億元，展現土洋法人同步偏多格局。"
        ),
    })
    findings_1230 = fact_checker.check_report_numerical_accuracy(clean_report, snapshot, tw_chips=chips_1230)
    assert [(f.field_path, f.expected, f.actual) for f in findings_1230] == [
        ("tw_chips.institutional_summary", "224.44", "244.44260643"),
    ]

    # 2026-12-28：投信連賣句內 -49.90 誤寫 -4.8967；期指前日變動 -881 誤寫 -81
    snapshot.tw_market.institutional.foreign_net_bn = 253.00
    snapshot.tw_market.institutional.trust_net_bn = -49.90
    snapshot.tw_market.institutional.dealer_net_bn = 20.69
    snapshot.tw_market.institutional.total_net_bn = 223.79
    snapshot.tw_market.futures.foreign_tx_net_oi = -99484
    snapshot.tw_market.futures.foreign_tx_oi_change = -881
    chips_1228 = outputs.tw_chips.model_copy(update={
        "institutional_summary": (
            "其中外資呈現連買 2 個交易日，單日大幅買超 252.9986 億元；"
            "投信則呈現連賣 3 個交易日，單日賣超 4.8967 億元；"
            "自營商買超 20.6888 億元。"
        ),
        "futures_oi_assessment": (
            "依據 2026-12-24 台灣期貨交易所數據，外資台指期淨未平倉水位為 -99,484 口，"
            "較前一日變動 -81 口（淨空單增加 81 口）。"
        ),
    })
    findings_1228 = fact_checker.check_report_numerical_accuracy(clean_report, snapshot, tw_chips=chips_1228)
    assert [(f.field_path, f.expected, f.actual) for f in findings_1228] == [
        ("tw_chips.institutional_summary", "-49.9", "-4.8967"),
        ("tw_chips.futures_oi_assessment", "-881", "-81.0"),
    ]


def test_tw_chips_remediation_via_deterministic_audit(case):
    settings, meta, snapshot, outputs = case
    snapshot.tw_market.institutional.foreign_net_bn = 224.44
    fallback_chips = daily_team._chips_research(snapshot)
    bad_chips = fallback_chips.model_copy(update={
        "institutional_summary": "外資買超 244.44 億元（呈現連買 4 個交易日）。",
    })
    captured = []
    safe_report, _, summary = fact_check_loop.run_deterministic_audit(
        settings, meta, snapshot, [], outputs.report, outputs.strategy_output,
        tw_chips=bad_chips, fallback_tw_chips=fallback_chips, on_tw_chips_remediated=captured.append,
    )
    assert summary.status == "DEGRADED_FALLBACK"
    assert "tw_chips.institutional_summary" in summary.remediated_fields
    assert len(captured) == 1
    assert captured[0].institutional_summary == fallback_chips.institutional_summary
    assert not fact_checker.check_report_numerical_accuracy(safe_report, snapshot, tw_chips=captured[0])


def test_tw_chips_non_flow_and_readonly_escalation(case, monkeypatch):
    _, _, snapshot, outputs = case
    clean_report = outputs.report.model_copy(update={
        "tw_chips_summary": "三大法人對台積電成交值約 500 億元；自營商避險操作對應融資餘額 300 億元。",
        "active_risk_summary": "外資台指期淨空單高檔，自營商較前一日變動 +200 口。",
    })
    assert fact_checker.check_report_numerical_accuracy(clean_report, snapshot) == []
    # tw_chips 縮寫「淨空」也要抓到錯
    snapshot.tw_market.futures.foreign_tx_net_oi = -99484
    bad_short = outputs.tw_chips.model_copy(update={
        "futures_oi_assessment": "外資台指期淨空 -9,484 口。",
    })
    assert [(f.field_path, f.expected, f.actual) for f in
            fact_checker.check_report_numerical_accuracy(clean_report, snapshot, tw_chips=bad_short)] == [
        ("tw_chips.futures_oi_assessment", "-99484", "-9484.0"),
    ]
    # 僅 tw_chips 錯誤時 AuditGateAgent 直接 escalate，不空轉 ReportReviser
    calls = _stub_audit(
        monkeypatch, lambda _: FactCheckAuditOutput(passed=True, summary="ok").model_dump_json(),
    )
    fallback_chips = daily_team._chips_research(snapshot)
    captured = []
    _, _, summary = _run(
        case, clean_report, tw_chips=bad_short, fallback_tw_chips=fallback_chips,
        on_tw_chips_remediated=captured.append,
    )
    assert summary.status == "DEGRADED_FALLBACK" and summary.rounds_executed == 1
    assert [name for name, _ in calls].count("ReportReviser") == 0
    assert captured and captured[0].futures_oi_assessment == fallback_chips.futures_oi_assessment

