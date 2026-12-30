"""确定性核对报告正文与展开后的预算试算。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from typing import Any

from src.calculators.budget_calculator import LOT_SHARES, build_allowed_tw_universe
from src.config_loader import AppSettings
from src.schemas.market import MarketSnapshot, NewsItem, QuoteSnapshot, RunMetadata
from src.schemas.reports import AuditFinding, AuditStatus, DailyReportSchema, TWChipsOutput
from src.schemas.strategy import STRATEGY_IDS, BudgetStrategyOutput

PCT_TOLERANCE = 0.05
BILLION_TWD_TOLERANCE = 0.2
FUTURES_OI_TOLERANCE = 50

_STANDARD_TIERS = {"tier_30k", "tier_200k", "tier_1000k"}
_NARRATIVE_FIELDS = (
    "regime_label", "one_line_us_summary", "one_line_tw_opening_bias",
    "key_conflict_or_watchpoint", "sox_and_ai_analysis", "ai_supply_chain_notes",
    "active_risk_summary", "macro_calendar_watch", "tw_chips_summary",
    "supply_chain_summary", "next_day_watchpoints",
)
_SCENARIO_FIELDS = ("trigger_condition", "expected_behavior", "watch_indicators_and_sectors")
_TW_CHIPS_FIELDS = (
    "institutional_summary",
    "futures_oi_assessment",
    "margin_retail_sentiment",
    "otc_vs_taiex_breadth",
    "key_chip_signals",
)
_SENTENCE = re.compile(r"[。！？；!?;\n]")
_SOURCE_ID = re.compile(r"\bN\d{3}\b", re.ASCII)
_PROMISE = re.compile(
    r"保證上漲|保證獲利|穩賺不賠|無腦買進|無腦買入|必漲|必跌無疑|目標價上看|"
    r"立即買進|立即賣出|閉眼買|歐印|建議(?:買進|買入|賣出|加碼|放空)\d+[張股]"
)
_ALL_IN = re.compile(r"(?<![a-z])all\s*in(?![a-z])")
_ANCHORS = re.compile(
    r"(?P<sox>費半|費城半導體|\^?SOX)|(?P<sp500>S&P\s*500|標普\s*500|\^GSPC)|"
    r"(?P<nasdaq>Nasdaq(?:\s*100)?|那斯達克|納斯達克|\^IXIC)|(?P<adr>TSM\s*ADR|台積電\s*ADR)|"
    r"(?P<nvda>NVDA|NVIDIA|輝達)|(?P<taiex>加權指數|TAIEX|\^TWII)|"
    r"(?P<oi>外資(?:台指)?期?(?:貨)?(?:淨)?未平倉(?:口數)?|外資(?:台指)?期(?:貨)?淨(?:空單?|多單?|口數))|"
    r"(?P<foreign>外資(?:現貨|(?:則)?(?:呈現)?連[買賣]|(?:單日|昨日|今日|同步|大幅)?(?:買賣超|買超|賣超)))|"
    r"(?P<trust>投信(?:現貨|(?:則)?(?:呈現)?連[買賣]|(?:單日|昨日|今日|同步|大幅)?(?:買賣超|買超|賣超)))|"
    r"(?P<dealer>自營商(?:現貨|(?:單日|昨日|今日|同步|大幅)?(?:買賣超|買超|賣超)))|"
    r"(?P<inst_total>三大法人(?:合計)?(?:買賣超|買超|賣超)|三大法人合計)|"
    r"(?P<other>道瓊|櫃買|台積電|美元指數|美元兌新台幣|"
    r"融資|融券|(?<![A-Z0-9])(?:VIX|DXY|US10Y|AMD|AVGO|AAPL|MSFT|META|AMZN|GOOGL|"
    r"INTC|MU|ASML|ARM|QCOM|SMCI|MRVL|QQQ|SPY|DIA|IWM|WTI|BTC)(?![A-Z0-9]))",
    re.IGNORECASE | re.ASCII,
)
_NUMBER = r"(?P<number>[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
_PCT = re.compile(_NUMBER + r"\s*%")
_FLOW = re.compile(_NUMBER + r"\s*億")
_OI = re.compile(_NUMBER + r"\s*口")
_CUMULATIVE_FLOW = re.compile(r"近\s*5\s*日|累計")
_OI_CHANGE = re.compile(r"增減|增加|減少|轉淨|變動量?|較前")
_OI_CHANGE_CLAUSE = re.compile(r"(?:較前(?:一)?(?:日|交易日)?變動|前次差|變動量為?)\s*" + _NUMBER + r"\s*口")
_OI_CONTEXT = re.compile(r"外資|台指期|淨未平倉|淨空|淨多")
_PREMIUM = re.compile(r"溢折價|溢價|折價")
_FLOW_DIRECTION = re.compile(r"買賣超|買超|賣超")
_NEGATIVE_MOVE = re.compile(r"(?:下跌|收跌|大跌|重挫|回跌|挫低|走低|跌)[約近逾達\s]*$")
_UNAVAILABLE = "此項資訊請以原始快照為準。"

_Path = tuple[str | int, ...]


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).replace("臺", "台")


def _compact_text(value: str) -> str:
    return "".join(_normalize(value).casefold().split())


def _has_compliance_promise(value: str) -> bool:
    normalized = _normalize(value).casefold()
    return bool(_PROMISE.search("".join(normalized.split())) or _ALL_IN.search(normalized))


def _format_path(path: _Path) -> str:
    return "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path).lstrip(".")


def _text_fields(value: Any, path: _Path) -> Iterator[tuple[_Path, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _text_fields(item, (*path, index))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _text_fields(item, (*path, key))


def _narrative(report: DailyReportSchema) -> Iterator[tuple[_Path, str]]:
    for field in _NARRATIVE_FIELDS:
        yield from _text_fields(getattr(report, field), (field,))
    for index, scenario in enumerate(report.scenarios):
        for field in _SCENARIO_FIELDS:
            yield ("scenarios", index, field), getattr(scenario, field)


def _tw_chips_text(tw_chips: TWChipsOutput | None) -> Iterator[tuple[_Path, str]]:
    if tw_chips is None:
        return
    for field in _TW_CHIPS_FIELDS:
        yield from _text_fields(getattr(tw_chips, field), ("tw_chips", field))


def _move(quote: QuoteSnapshot | None) -> float | None:
    return quote.change_pct if quote else None


def _number(match: re.Match[str], direction: str = "") -> float:
    raw = match["number"].replace(",", "").replace("−", "-")
    result = float(raw)
    if not raw.startswith(("+", "-")) and direction in {"賣超", "淨空單", "折價", "下跌", "跌"}:
        return -result
    return result


def _numeric_claims(
    sentence: str, snapshot: MarketSnapshot, percentages: dict[str, float | None],
) -> Iterator[tuple[float, float | int | None, float]]:
    anchors = list(_ANCHORS.finditer(sentence))
    for index, anchor in enumerate(anchors):
        kind = anchor.lastgroup
        if kind == "other":
            continue
        boundary = anchors[index + 1].start() if index + 1 < len(anchors) else len(sentence)
        window = sentence[anchor.end():min(boundary, anchor.end() + 29)]
        label = anchor[0]
        if kind in ("foreign", "trust", "dealer", "inst_total"):
            match = _FLOW.search(window)
            if match:
                context = sentence[max(0, anchor.start() - 6):anchor.end() + match.start()]
                if _CUMULATIVE_FLOW.search(context):
                    continue
                directions = _FLOW_DIRECTION.findall(label + window[:match.start()])
                inst = snapshot.tw_market.institutional
                expected_map = {
                    "foreign": inst.foreign_net_bn,
                    "trust": inst.trust_net_bn,
                    "dealer": inst.dealer_net_bn,
                    "inst_total": inst.total_net_bn,
                }
                yield _number(match, directions[-1] if directions else ""), expected_map[kind], BILLION_TWD_TOLERANCE
        elif kind == "oi":
            match = _OI.search(window)
            if match and not _OI_CHANGE.search(sentence[max(0, anchor.start() - 4):anchor.end() + match.start()]):
                yield (
                    _number(match, "淨空單" if "淨空單" in label else ""),
                    snapshot.tw_market.futures.foreign_tx_net_oi,
                    FUTURES_OI_TOLERANCE,
                )
        else:
            prefix_end = 0
            for match in _PCT.finditer(window):
                prefix = window[prefix_end:match.start()]
                prefix_end = match.end()
                premium = _PREMIUM.search(prefix) if kind == "adr" else None
                if premium:
                    actual = _number(match)
                    if premium[0] != "溢折價":
                        actual = -abs(actual) if premium[0] == "折價" else abs(actual)
                    yield actual, snapshot.tsm_adr.premium_pct, PCT_TOLERANCE
                else:
                    direction = "跌" if _NEGATIVE_MOVE.search(prefix) else ""
                    yield _number(match, direction), percentages[kind], PCT_TOLERANCE
                if kind != "adr":
                    break
    if _OI_CONTEXT.search(sentence):
        for match in _OI_CHANGE_CLAUSE.finditer(sentence):
            prefix = sentence[max(0, match.start() - 12):match.start()]
            if re.search(r"自營商|投信", prefix):
                continue
            yield _number(match), snapshot.tw_market.futures.foreign_tx_oi_change, FUTURES_OI_TOLERANCE


def check_report_numerical_accuracy(
    report: DailyReportSchema, snapshot: MarketSnapshot, tw_chips: TWChipsOutput | None = None,
) -> list[AuditFinding]:
    percentages = {
        "sox": _move(snapshot.us_indices.get("^SOX")),
        "sp500": _move(snapshot.us_indices.get("^GSPC")),
        "nasdaq": _move(snapshot.us_indices.get("^IXIC")),
        "adr": _move(snapshot.us_tech_bellwethers.get("TSM")),
        "nvda": _move(snapshot.us_tech_bellwethers.get("NVDA")),
        "taiex": _move(snapshot.tw_benchmarks.get("^TWII") or snapshot.tw_market.taiex_index),
    }
    sources = [*_narrative(report), *_tw_chips_text(tw_chips)]
    return [
        AuditFinding(
            code="CRITICAL_NUMERICAL_ERROR", field_path=_format_path(path),
            message="正文数值与市场快照不符", expected=str(expected), actual=str(actual),
        )
        for path, value in sources
        for sentence in _SENTENCE.split(_normalize(value))
        for actual, expected, tolerance in _numeric_claims(sentence, snapshot, percentages)
        if expected is None or abs(actual - expected) > tolerance + 1e-9
    ]


def check_budget_strategy_audit(
    strategy_output: BudgetStrategyOutput | None,
    settings: AppSettings,
    snapshot: MarketSnapshot,
    run_meta: RunMetadata,
) -> list[AuditFinding]:
    if strategy_output is None:
        return []
    findings: list[AuditFinding] = []

    def flag(code: str, path: str, message: str) -> None:
        findings.append(AuditFinding(code=code, field_path=f"strategy_output.{path}", message=message))

    universe = build_allowed_tw_universe(settings, snapshot)
    plans = strategy_output.plans
    if len(plans) != len(STRATEGY_IDS) or {plan.blueprint.strategy_id for plan in plans} != STRATEGY_IDS:
        flag("BUDGET_INVARIANT_ERROR", "plans", "须具备稳健、均衡与积极三种策略")
    for index, plan in enumerate(plans):
        path = f"plans[{index}]"
        blueprint = plan.blueprint
        tier_keys = {tier.tier_key for tier in plan.tiers}
        if not _STANDARD_TIERS <= tier_keys or len(tier_keys) != len(plan.tiers):
            flag("BUDGET_INVARIANT_ERROR", f"{path}.tiers", "标准预算级距缺失或重复")
        for field in ("stop_loss_discipline", "invalidated_if", "core_thesis"):
            if not getattr(blueprint, field).strip():
                flag("MISSING_RISK_CONTROL", f"{path}.blueprint.{field}", "策略风控字段为空")
        for a_idx, allocation in enumerate(blueprint.allocations):
            a_path = f"{path}.blueprint.allocations[{a_idx}]"
            if not allocation.entry_note.strip() or not allocation.stop_loss_pct > 0:
                flag("MISSING_RISK_CONTROL", a_path, "配置须包含进场观察与正数停损幅度")
        for t_idx, tier in enumerate(plan.tiers):
            tier_path = f"{path}.tiers[{t_idx}]"
            if tier.total_invested_twd > tier.budget_twd:
                flag("BUDGET_OVERSPEND", tier_path, "投入金额超过预算")
            if (
                tier.cash_reserve_twd < 0
                or tier.total_invested_twd + tier.cash_reserve_twd != tier.budget_twd
                or sum(position.total_cost_twd for position in tier.positions) != tier.total_invested_twd
                or sum(position.buy_fee_twd for position in tier.positions) != tier.total_buy_fee_twd
            ):
                flag("BUDGET_INVARIANT_ERROR", tier_path, "投入金额、现金留存或手续费无法对账")
            for p_idx, position in enumerate(tier.positions):
                p_path = f"{tier_path}.positions[{p_idx}]"
                security = universe.get(position.code)
                if (
                    position.total_cost_twd != position.gross_amount_twd + position.buy_fee_twd
                    or position.total_shares != position.whole_lots * LOT_SHARES + position.odd_shares
                    or min(position.gross_amount_twd, position.buy_fee_twd, position.whole_lots) < 0
                    or not 0 <= position.odd_shares < LOT_SHARES
                ):
                    flag("BUDGET_INVARIANT_ERROR", p_path, "持仓金额或股数无法对账")
                if security is None or any(
                    getattr(position, key) != security[key] for key in ("ticker", "name", "asset_type")
                ):
                    flag("BUDGET_INVARIANT_ERROR", p_path, "持仓标的不符白名单")
    forbidden = tuple(filter(None, map(_compact_text, settings.budget_tiers["forbidden_instruments"])))
    for path, value in _text_fields(strategy_output.model_dump(), ()):
        normalized = _compact_text(value)
        if any(term in normalized for term in forbidden):
            flag("FORBIDDEN_INSTRUMENT", _format_path(path), "策略文字包含禁用商品或工具")
        if _has_compliance_promise(value):
            flag("COMPLIANCE_PROMISE", _format_path(path), "策略文字包含喊单或收益承诺")
    return findings


def check_date_consistency(
    report: DailyReportSchema, run_meta: RunMetadata, strategy_output: BudgetStrategyOutput | None = None,
) -> list[AuditFinding]:
    fields = [("trade_date_tst", report.trade_date_tst, run_meta.trade_date_tst)]
    if strategy_output is not None:
        fields.extend([
            ("strategy_output.trade_date_tst", strategy_output.trade_date_tst, run_meta.trade_date_tst),
            ("strategy_output.mode", strategy_output.mode, run_meta.mode),
        ])
    return [
        AuditFinding(code="DATE_MISMATCH", field_path=path, message="日期或模式与本次运行不符",
                     expected=expected, actual=actual)
        for path, actual, expected in fields if actual != expected
    ]


def check_source_citations(report: DailyReportSchema, news_bundle: list[NewsItem]) -> list[AuditFinding]:
    valid = {item.source_id for item in news_bundle}
    fields = [
        (("cited_source_ids", index), [source]) for index, source in enumerate(report.cited_source_ids)
    ]
    fields.extend((path, _SOURCE_ID.findall(value)) for path, value in _narrative(report))
    return [
        AuditFinding(code="INVALID_SOURCE_ID", field_path=_format_path(path), message="来源编号不在新闻快照中",
                     actual=source)
        for path, sources in fields for source in dict.fromkeys(sources) if source not in valid
    ]


def check_report_compliance_language(report: DailyReportSchema) -> list[AuditFinding]:
    return [
        AuditFinding(code="COMPLIANCE_PROMISE", field_path=_format_path(path), message="正文包含喊单或收益承诺")
        for path, value in _narrative(report) if _has_compliance_promise(value)
    ]


def run_deterministic_fact_check(
    settings: AppSettings, run_meta: RunMetadata, snapshot: MarketSnapshot, news_bundle: list[NewsItem],
    report: DailyReportSchema, strategy_output: BudgetStrategyOutput | None = None,
    *, tw_chips: TWChipsOutput | None = None,
) -> list[AuditFinding]:
    return [
        *check_report_numerical_accuracy(report, snapshot, tw_chips=tw_chips),
        *check_budget_strategy_audit(strategy_output, settings, snapshot, run_meta),
        *check_date_consistency(report, run_meta, strategy_output),
        *check_source_citations(report, news_bundle),
        *check_report_compliance_language(report),
    ]


def remediate_tw_chips_findings(
    tw_chips: TWChipsOutput | None,
    findings: list[AuditFinding],
    fallback_tw_chips: TWChipsOutput | None,
) -> tuple[TWChipsOutput | None, list[str]]:
    if tw_chips is None:
        return None, []
    flagged = [
        finding.field_path.removeprefix("tw_chips.")
        for finding in findings
        if finding.severity == "CRITICAL" and finding.field_path.startswith("tw_chips.")
    ]
    if not flagged:
        return tw_chips, []
    updates: dict[str, Any] = {}
    remediated: set[str] = set()
    for target in flagged:
        field = target.split("[", 1)[0].split(".", 1)[0]
        if field not in _TW_CHIPS_FIELDS:
            continue
        if field == "key_chip_signals":
            updates[field] = list(fallback_tw_chips.key_chip_signals) if fallback_tw_chips is not None else []
        else:
            updates[field] = getattr(fallback_tw_chips, field) if fallback_tw_chips is not None else _UNAVAILABLE
        remediated.add(f"tw_chips.{field}")
    if not updates:
        return tw_chips, []
    return tw_chips.model_copy(update=updates), sorted(remediated)


def _replace_text(data: dict, path: _Path, value: str) -> None:
    target = data
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value


def apply_deterministic_fallback_remediation(
    report: DailyReportSchema,
    strategy_output: BudgetStrategyOutput | None,
    findings: list[AuditFinding],
    *,
    fallback_report: DailyReportSchema | None,
    fallback_strategy: BudgetStrategyOutput | None,
    valid_source_ids: set[str],
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
) -> tuple[DailyReportSchema, BudgetStrategyOutput | None, list[str]]:
    data = report.model_dump()
    narrative = {_format_path(path): (path, value) for path, value in _narrative(report)}
    fallback = dict(_narrative(fallback_report)) if fallback_report is not None else {}
    if fallback_report is not None:
        by_type = {scenario.scenario_type: scenario for scenario in fallback_report.scenarios}
        for index, scenario in enumerate(report.scenarios):
            replacement = by_type.get(scenario.scenario_type)
            for key in _SCENARIO_FIELDS:
                fallback["scenarios", index, key] = getattr(replacement, key, _UNAVAILABLE)
    remediated: set[str] = set()
    for finding in findings:
        if finding.severity != "CRITICAL":
            continue
        field = finding.field_path.removeprefix("draft_report.").removeprefix("report.")
        if field in {"strategy_output", "budget_strategy", "strategy"} or field.startswith(
            ("strategy_output.", "budget_strategy.", "strategy.", "plans[")
        ):
            strategy_output = fallback_strategy
            remediated.add("strategy_output")
        elif field == "tw_chips" or field.startswith("tw_chips."):
            # 筹码研究字段由 remediate_tw_chips_findings 单独定向替换。
            continue
        elif field in {"trade_date_tst", "mode", "tsi_score", "alert_level"}:
            locked = {
                "trade_date_tst": run_meta.trade_date_tst, "mode": run_meta.mode,
                "tsi_score": snapshot.baseline_tsi_score, "alert_level": snapshot.baseline_alert_level,
            }
            if locked[field] is not None:
                data[field] = locked[field]
            remediated.add(field)
        elif finding.code == "INVALID_SOURCE_ID" or field.startswith("cited_source_ids"):
            # 所有引用一次清洗，避免列表索引随删除漂移。
            continue
        else:
            affected = [
                (name, path) for name, (path, _) in narrative.items()
                if name == field or name.startswith((field + "[", field + "."))
            ]
            if not affected:
                affected = [(name, path) for name, (path, _) in narrative.items()]
                data["cited_source_ids"] = []
            for name, path in affected:
                _replace_text(data, path, fallback.get(path, _UNAVAILABLE))
                remediated.add(name)
    sanitized = DailyReportSchema.model_validate(data)
    for path, value in _narrative(sanitized):
        clean = _SOURCE_ID.sub(lambda match: match[0] if match[0] in valid_source_ids else "來源待核實", value)
        if clean != value:
            _replace_text(data, path, clean)
            remediated.add(_format_path(path))
    valid_citations = [source for source in data["cited_source_ids"] if source in valid_source_ids]
    if valid_citations != report.cited_source_ids:
        remediated.add("cited_source_ids")
    data["cited_source_ids"] = valid_citations
    return DailyReportSchema.model_validate(data), strategy_output, sorted(remediated)


def build_audit_badge_text(status: AuditStatus, *, has_strategy: bool = True) -> str:
    budget = "與 9 組預算試算" if has_strategy else ""
    if status == "PASSED_R1":
        return f"✅ A6 事實查核{budget}全數通過（第 1 輪通過）"
    if status == "PASSED_R2":
        return f"✅ A6 事實查核{budget}全數通過（經第 2 輪修訂通過）"
    if status == "DETERMINISTIC_ONLY":
        subjects = "數值、來源與 9 組預算" if has_strategy else "數值與來源"
        return f"✅ 確定性{subjects}硬核對通過（語意稽核未啟用或降級跳過）"
    return "⚠️ 本份報告部分語意或數值查核項目已降級為原始數據呈現"
