"""Jinja2 Markdown renderer matching 05-report-and-alert-templates.md."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit

from jinja2 import Template

from src.calculators.fact_checker import _has_compliance_promise
from src.calculators.premarket_checklist import PremarketChecklist, build_premarket_checklist
from src.calculators.sentinel_state import AlertEventRecord
from src.config_loader import REPORTS_DIR, TAIPEI_TZ
from src.publishers.archive_bundle import (
    LLM_DEGRADED_MARKER,
    SENTINEL_REPORT_PATH,
    UNASSESSABLE_MARKER,
    guarded_paper_report_path,
    is_degraded_report_text,
    is_unassessable_report_text,
)
from src.publishers.market_disclosure import (
    BUDGET_PAUSED, UNASSESSABLE_LABEL, market_data_dates, market_data_gaps, rss_health_detail,
)
from src.schemas.market import MarketSnapshot, NewsItem, QuoteSnapshot, RunMetadata
from src.schemas.paper_eval import PAPER_DISCLAIMER, STRATEGY_LABELS, PaperEvalStats, PaperEvalSummary
from src.schemas.reports import AuditSummary, DailyReportSchema, SupplyChainOutput, TWChipsOutput, USLinkageOutput
from src.schemas.sentinel import SentinelAlertSchema
from src.schemas.strategy import BudgetStrategyOutput

ALERT_EMOJI_MAP = {
    "L0": "🟢",
    "L1": "🔵",
    "L2": "🟡",
    "L3": "🟠",
    "L4": "🔴",
}

_NEWS_ID = re.compile(r"\bN\d{3}\b", re.ASCII)
_NEGATIVE_STREAK = re.compile(r"(連[買賣])[^\S\r\n]*[-−－][^\S\r\n]*(?=\d)")

PREMARKET_TEMPLATE = Template(
    """{% if run_meta.is_llm_degraded %}{{ llm_degraded_marker }}
{% endif %}# 台股盤前美股連動早報｜{{ run_meta.trade_date_tst }}{% if run_meta.is_mock %}（模擬驗證示範）{% elif run_meta.is_llm_degraded %}（⚠️ LLM 降級模式）{% endif %}

> **動盪風險燈號**：{{ alert_emoji }} **{{ report.alert_level }} {{ report.regime_label }}**（TSI：{{ report.tsi_score }} / 100）  
> **產出時間**：{{ run_meta.generated_at_tst }} (TST)｜**資料健康狀態**：{{ data_health_badge }}  
> **資料日期**｜{{ market_data_dates }}
> **RSS 來源健康**｜{{ rss_health }}
{% if audit_metadata %}{{ audit_metadata }}
{% endif -%}
>
> **管線階段**：{% if run_meta.is_llm_degraded %}⚠️ LLM 降級規則模式（真實行情與新聞快照 → 確定性規則合成器 → A7 排版推播官）{% elif semantic_audit_executed and not run_meta.is_mock %}Phase 3A（跨市場、台股籌碼與產業研究 → 策略合成、預算試算與 A6 事實合規稽核）{% elif extra_sections %}Phase 2（跨市場、台股籌碼與產業研究 → 策略合成與預算試算）{% else %}Phase 1 MVP（A1 美股連動分析師 → A5 首席策略合成官 → A7 排版推播官）{% endif %}
{% if run_meta.is_llm_degraded %}
> **⚠️ LLM 降級原因**：{{ run_meta.llm_degraded_reason or "Gemini ADK 暫時不可用，改以真實數據搭配規則引擎產出" }}（恢復正式 LLM 後重跑將自動覆蓋本檔）
{% endif %}
{% if snapshot.data_gaps %}
> **⚠️ 資料缺口**｜{{ snapshot.data_gaps | join("；") }}
{% endif %}{% if recent_alerts_section %}

{{ recent_alerts_section }}{% endif %}

---

{{ premarket_checklist_section }}

---

## 一、30 秒核心摘要（Executive TL;DR）
- **隔夜美股定調**：{{ report.one_line_us_summary }}
- **台股開盤牽引**：{{ report.one_line_tw_opening_bias }}
- **今日最大變數／訊號衝突**：{{ report.key_conflict_or_watchpoint }}

---

## 二、美股科技權值與跨市場快照（唯一權威數值表）

{{ snapshot_table }}

---

## 三、美股連動與 AI 供應鏈重點解讀
1. **費半與 AI 龍頭歸因**：{{ report.sox_and_ai_analysis }}
2. **TSM ADR 對台積電 (2330) 傳導研判**（傾向：**{{ us_linkage.tsm_adr_implication.tw_2330_opening_bias }}**）：{{ us_linkage.tsm_adr_implication.reasoning }}
3. **總經利率與匯率壓力**：{{ us_linkage.macro_rates_fx_pressure }}
4. **台廠 AI 供應鏈觀察重點**：
{% for note in report.ai_supply_chain_notes -%}
   - {{ note }}
{% endfor %}

{% if us_linkage.key_us_movers %}
### 美股指標個股連動表

| 美股標的 | 單日漲跌 | 主要驅動因子 | 連動台股族群 | 來源 |
|---|---:|---|---|---|
{% for m in us_linkage.key_us_movers -%}
| `{{ m.ticker }}` | {{ fmt_pct(m.change_pct) }} | {{ m.driver }} | {{ m.tw_linked_group }} | {{ m.source_ids | join(", ") or "快照" }} |
{% endfor %}
{% endif %}

---

## 四、市場動盪監控與總經行事曆
- **風險狀態摘要**：{{ report.active_risk_summary }}
{% if report.macro_calendar_watch -%}
- **重點關注事件**：
{% for ev in report.macro_calendar_watch -%}
  - {{ ev }}
{% endfor %}
{% endif %}

---

## 五、今日台股三情境劇本與觀察清單（純研究輔助）

| 情境 | 盤中觸發條件 | 潛在盤勢特徵 | 建議重點觀察指標／族群 |
|---|---|---|---|
{% for sc in report.scenarios -%}
| **{{ sc.scenario_type }}** | {{ sc.trigger_condition }} | {{ sc.expected_behavior }} | {{ sc.watch_indicators_and_sectors }} |
{% endfor %}

---

{% if extra_sections %}{{ extra_sections }}

---

{% endif %}"""
)


def _fmt_num(val: float | None, decimals: int = 2, suffix: str = "") -> str:
    if val is None:
        return "N/A"
    return f"{val:,.{decimals}f}{suffix}"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{val:+.2f}%"


def _fmt_bps(quote: QuoteSnapshot | None) -> str:
    if quote is None or quote.change is None:
        return "N/A"
    bps = quote.change * 100.0
    return f"{bps:+.1f} bps"


def _build_snapshot_rows(snapshot: MarketSnapshot, *, postmarket: bool = False) -> list[dict[str, str]]:
    def _q(bucket: dict[str, QuoteSnapshot], key: str) -> QuoteSnapshot | None:
        return bucket.get(key)

    sp = _q(snapshot.us_indices, "^GSPC")
    ix = _q(snapshot.us_indices, "^IXIC")
    sox = _q(snapshot.us_indices, "^SOX")
    tsm = _q(snapshot.us_tech_bellwethers, "TSM")
    nvda = _q(snapshot.us_tech_bellwethers, "NVDA")
    avgo = _q(snapshot.us_tech_bellwethers, "AVGO")
    us10y = _q(snapshot.macro_indicators, "^TNX")
    vix = _q(snapshot.macro_indicators, "^VIX")
    fx = _q(snapshot.macro_indicators, "TWD=X")
    nq = _q(snapshot.macro_indicators, "NQ=F")
    twii = _q(snapshot.tw_benchmarks, "^TWII")

    rows = [
        {
            "label": "S&P 500 (`^GSPC`)",
            "close": _fmt_num(sp.close if sp else None),
            "change": _fmt_pct(sp.change_pct if sp else None),
            "note": sp.as_of_date or "美股大盤基準" if sp else "資料暫缺",
        },
        {
            "label": "Nasdaq Composite (`^IXIC`)",
            "close": _fmt_num(ix.close if ix else None),
            "change": _fmt_pct(ix.change_pct if ix else None),
            "note": "美股科技大盤",
        },
        {
            "label": "費城半導體 (`^SOX`)",
            "close": _fmt_num(sox.close if sox else None),
            "change": _fmt_pct(sox.change_pct if sox else None),
            "note": "台股半導體核心連動指標",
        },
        {
            "label": "台積電 ADR (`TSM`)",
            "close": _fmt_num(tsm.close if tsm else None, suffix=" USD"),
            "change": _fmt_pct(tsm.change_pct if tsm else None),
            "note": snapshot.tsm_adr.note or "晶圓代工權值指標",
        },
        {
            "label": "輝達 (`NVDA`)",
            "close": _fmt_num(nvda.close if nvda else None, suffix=" USD"),
            "change": _fmt_pct(nvda.change_pct if nvda else None),
            "note": "AI 伺服器 / 散熱風向球",
        },
        {
            "label": "博通 (`AVGO`)",
            "close": _fmt_num(avgo.close if avgo else None, suffix=" USD"),
            "change": _fmt_pct(avgo.change_pct if avgo else None),
            "note": "ASIC / 高速傳輸指標",
        },
        {
            "label": "那斯達克 100 期貨 (`NQ=F`)",
            "close": _fmt_num(nq.close if nq else None),
            "change": _fmt_pct(nq.change_pct if nq else None),
            "note": "美股電子盤延續溫度",
        },
        {
            "label": "美 10 年債殖利率 (`^TNX`)",
            "close": _fmt_num(us10y.close if us10y else None, suffix="%"),
            "change": _fmt_bps(us10y),
            "note": "科技股估值利率壓力指標",
        },
        {
            "label": "恐慌指數 (`^VIX`)",
            "close": _fmt_num(vix.close if vix else None),
            "change": _fmt_pct(vix.change_pct if vix else None),
            "note": "市場避險情緒溫度",
        },
        {
            "label": "美元／台幣 (`TWD=X`)",
            "close": _fmt_num(fx.close if fx else None, decimals=3),
            "change": _fmt_pct(fx.change_pct if fx else None),
            "note": "外資匯入／匯出風向",
        },
        {
            "label": "台灣加權指數 (`^TWII`)" if postmarket else "台灣加權指數前收 (`^TWII`)",
            "close": _fmt_num(twii.close if twii else None),
            "change": _fmt_pct(twii.change_pct if twii else None),
            "note": (twii.as_of_date or ("當日台股基準" if postmarket else "前一日台股基準"))
            if twii else "資料暫缺",
        },
    ]
    emitted = {"^GSPC", "^IXIC", "^SOX", "TSM", "NVDA", "AVGO", "NQ=F", "^TNX", "^VIX", "TWD=X", "^TWII"}
    for bucket, price_suffix in (
        (snapshot.us_indices, ""),
        (snapshot.macro_indicators, ""),
        (snapshot.us_tech_bellwethers, " USD"),
        (snapshot.tw_benchmarks, ""),
    ):
        for ticker, quote in sorted(bucket.items()):
            if ticker in emitted:
                continue
            emitted.add(ticker)
            suffix = ""
            if quote.unit == "pct":
                suffix = "%"
            elif quote.unit == "price":
                suffix = price_suffix
            rows.append({
                "label": f"{quote.name} (`{ticker}`)",
                "close": _fmt_num(quote.close, decimals=3 if quote.unit == "fx" else 2, suffix=suffix),
                "change": _fmt_bps(quote)
                if quote.unit == "pct" and quote.change is not None else _fmt_pct(quote.change_pct),
                "note": "／".join(filter(None, (quote.as_of_date, quote.flag or quote.tw_linked_group))) or "—",
            })
    return rows


def _render_snapshot_table(snapshot: MarketSnapshot, *, postmarket: bool = False) -> str:
    return "\n".join([
        "| 指標 / 標的 | 最新收盤 | 單日漲跌 | 關鍵備註 / 異常旗標 |",
        "|---|---:|---:|---|",
        *(_row(row["label"], row["close"], row["change"], row["note"])
          for row in _build_snapshot_rows(snapshot, postmarket=postmarket)),
    ])


def _filter_cited_news(
    rendered_body: str, news_bundle: list[NewsItem], us_linkage: USLinkageOutput | None = None,
) -> list[NewsItem]:
    source_ids = set(_NEWS_ID.findall(rendered_body))
    if us_linkage is not None:
        for mover in us_linkage.key_us_movers:
            for source in mover.source_ids:
                source_ids.update(_NEWS_ID.findall(source))
    return sorted((news for news in news_bundle if news.source_id in source_ids), key=lambda news: news.source_id)


def _render_news_index(body: str, news_bundle: list[NewsItem], us_linkage: USLinkageOutput) -> str:
    cited = _filter_cited_news(body, news_bundle, us_linkage)
    return "\n".join(
        f"- `[{item.source_id}]` [{item.title}]({item.url})（{item.source_name}，{item.published_at_tst} TST）"
        for item in cited
    ) if cited else "- 本次報告正文未直接引用外部 RSS 新聞條目。"


def report_output_path(trade_date_tst: str, mode: str = "premarket") -> Path:
    """Return canonical archive path: reports/YYYY/MM/YYYY-MM-DD-{mode}.md."""
    year, month, _ = trade_date_tst.split("-")
    return REPORTS_DIR / year / month / f"{trade_date_tst}-{mode}.md"


def is_degraded_report_file(path: Path) -> bool:
    """Check whether an existing archive report was produced in LLM degraded mode."""
    if not path.exists():
        return False
    try:
        head = path.read_text(encoding="utf-8")[:512]
    except OSError:
        return False
    return is_degraded_report_text(head)


def is_unassessable_report_file(path: Path) -> bool:
    """检查已有归档报告是否为不可评估报告（兼容未带注释标记的旧档）。"""
    if not path.exists():
        return False
    try:
        head = path.read_text(encoding="utf-8")[:512]
    except OSError:
        return False
    return is_unassessable_report_text(head)


def _recent_alert_lines(recent_alerts: list[AlertEventRecord] | None) -> list[str]:
    if not recent_alerts:
        return []
    lines = ["", "## 近 24 小時市場動盪哨兵活躍警訊（L3/L4）", ""]
    for alert in recent_alerts:
        path = alert.last_report_path
        link = f"｜[警訊全文](../../{path.removeprefix('reports/')})" if SENTINEL_REPORT_PATH.fullmatch(path) else ""
        stamp = alert.last_pushed_at_tst
        stamp = stamp.astimezone(TAIPEI_TZ) if stamp.tzinfo else stamp.replace(tzinfo=TAIPEI_TZ)
        lines.append(
            f"- **{alert.last_alert_level}**｜TSI {alert.last_tsi_score}/100｜{alert.last_verification_status}"
            f"｜最後推播 {stamp:%Y-%m-%d %H:%M} TST｜指紋 `{alert.event_fingerprint}`{link}"
        )
    return lines


def render_unassessable_markdown(
    run_meta: RunMetadata, snapshot: MarketSnapshot, *, recent_alerts: list[AlertEventRecord] | None = None,
) -> str:
    heading = "台股盤後覆盤與籌碼策略日報" if run_meta.mode == "postmarket" else "台股盤前美股連動早報"
    return "\n".join([
        UNASSESSABLE_MARKER,
        f"# {heading}｜{run_meta.trade_date_tst}",
        "",
        f"> **資料狀態與動盪評估**｜{UNASSESSABLE_LABEL}",
        f"> **產出時間**｜{run_meta.generated_at_tst} (TST)",
        f"> **資料日期**｜{market_data_dates(snapshot)}",
        f"> **RSS 來源健康**｜{rss_health_detail(snapshot)}",
        *_recent_alert_lines(recent_alerts),
        "",
        "## 資料缺口",
        "",
        *(f"- {gap}" for gap in market_data_gaps(snapshot)),
        "",
        BUDGET_PAUSED,
        "",
    ])


def _audit_metadata(summary: AuditSummary | None) -> list[str]:
    if summary is None:
        return []
    badge = _NEWS_ID.sub("來源編號", summary.badge_text)
    lines = [f"> **稽核狀態**｜{badge}"]
    if summary.status == "DEGRADED_FALLBACK" and summary.remediated_fields:
        fields = _NEWS_ID.sub("來源編號", "、".join(summary.remediated_fields))
        lines.append(f"> **⚠️ 稽核降級處理**｜已自動修正或改用原始快照呈現（涉及項目：{fields}）")
    return lines


def render_premarket_markdown(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    us_linkage: USLinkageOutput,
    report: DailyReportSchema,
    news_bundle: list[NewsItem],
    tw_chips: TWChipsOutput | None = None,
    supply_chain: SupplyChainOutput | None = None,
    strategy_output: BudgetStrategyOutput | None = None,
    *,
    audit_summary: AuditSummary | None = None,
    recent_alerts: list[AlertEventRecord] | None = None,
) -> str:
    """Render the complete premarket Markdown report."""
    if snapshot.data_status == "UNASSESSABLE":
        return render_unassessable_markdown(run_meta, snapshot, recent_alerts=recent_alerts)
    health_badge = "🟢 全部來源正常" if snapshot.data_status == "HEALTHY" else "🟡 部分來源降級（已標註）"
    sections = []
    if tw_chips is not None:
        sections.append(_render_chips(snapshot, tw_chips, "台股前日籌碼與期權摘要表"))
    if supply_chain is not None:
        sections.append(_render_supply(snapshot, supply_chain, "AI 供應鏈焦點族群"))
    if strategy_output is not None:
        sections.append(_render_strategies(strategy_output))
    body = PREMARKET_TEMPLATE.render(
        premarket_checklist_section=_render_premarket_checklist(build_premarket_checklist(snapshot, report)),
        run_meta=run_meta,
        snapshot=snapshot,
        us_linkage=us_linkage,
        report=report,
        alert_emoji=ALERT_EMOJI_MAP.get(report.alert_level, "🔵"),
        data_health_badge=health_badge,
        market_data_dates=market_data_dates(snapshot),
        rss_health=rss_health_detail(snapshot),
        audit_metadata="\n".join(_audit_metadata(audit_summary)),
        recent_alerts_section="\n".join(_recent_alert_lines(recent_alerts)[1:]),
        semantic_audit_executed=audit_summary is not None and audit_summary.semantic_audit_executed,
        snapshot_table=_render_snapshot_table(snapshot),
        fmt_pct=_fmt_pct,
        llm_degraded_marker=LLM_DEGRADED_MARKER,
        extra_sections="\n\n".join(sections),
    )
    return "\n\n".join([
        _NEGATIVE_STREAK.sub(r"\1 ", body.rstrip()),
        "## 六、資料來源索引與免責聲明",
        _render_news_index(body, news_bundle, us_linkage),
        "> *免責聲明：本報告由自動化 AI 團隊彙整公開資料生成，僅供財經研究參考，不構成任何投資建議、獲利保證或買賣依據。*",
    ])


def _render_premarket_checklist(checklist: PremarketChecklist) -> str:
    return "\n".join([
        "## 開盤前四步檢查表（快速判讀摘要）", "",
        _row("步驟", "檢查項目", "數值", "方向", "一句判讀"), "|---:|---|---|---|---|",
        *(_row(str(s.step_no), s.name, s.value_text, s.direction, s.interpretation) for s in checklist.steps),
        "", f"> **四步綜合判讀（與 TSI 並列對照）**：{checklist.summary_interpretation}",
    ])


def _cell(value: str) -> str:
    return " ".join(value.split()).replace("|", "\\|")


def _row(*cells: str) -> str:
    return "| " + " | ".join(_cell(value) for value in cells) + " |"


def _fmt_signed(value: float | int | None, decimals: int = 0) -> str:
    return f"{value:+,.{decimals}f}" if value is not None else "N/A"


def _streak(count: int, flow: float | None) -> str:
    if flow is None:
        return "N/A"
    if not count:
        return "—"
    return f"連{'買' if count > 0 else '賣'} {abs(count)} 個交易日"


def short_shares_to_lots(shares: int) -> int | float:
    lots, remainder = divmod(shares, 1000)
    return shares / 1000 if remainder else lots


def format_short_lots(shares: int | None, *, signed: bool = False, suffix: str = "") -> str:
    if shares is None:
        return "N/A"
    lots = short_shares_to_lots(shares)
    decimals = 0 if isinstance(lots, int) else 1
    return f"{lots:{'+' if signed else ''},.{decimals}f}{suffix}"


def format_futures_oi_change(net_oi: int | None, oi_change: int | None) -> str:
    if oi_change is None:
        return "N/A"
    if oi_change == 0:
        return "0（持平）"
    change = f"{oi_change:+,}"
    if net_oi is None:
        return f"{change} 口"

    prev_oi = net_oi - oi_change
    if prev_oi < 0 < net_oi:
        return f"{change}（由淨空轉淨多）"
    if prev_oi > 0 > net_oi:
        return f"{change}（由淨多轉淨空）"
    if net_oi == 0:
        side = "空" if prev_oi < 0 else "多"
        return f"{change}（淨{side}單歸零）"
    side = "空" if net_oi < 0 else "多"
    direction = "增加" if (net_oi > 0) == (oi_change > 0) else "減少"
    return f"{change}（淨{side}單{direction} {abs(oi_change):,} 口）"


def _render_chips(snapshot: MarketSnapshot, chips: TWChipsOutput, heading: str) -> str:
    tw = snapshot.tw_market
    inst, margin, futures = tw.institutional, tw.margin, tw.futures
    inst_ref = f"{inst.trade_date or 'N/A'}／{inst.source}"
    margin_ref = f"{margin.trade_date or 'N/A'}／{margin.source}"
    futures_ref = f"{futures.trade_date or 'N/A'}／{futures.source}"
    lines = [
        f"## {heading}", "",
        "| 指標 | 數值 | 日期／來源 | 變化 |",
        "|---|---:|---|---|",
        _row("上市外資買賣超（億元）", _fmt_signed(inst.foreign_net_bn, 2), inst_ref, _streak(inst.foreign_streak_days, inst.foreign_net_bn)),
        _row("上市投信買賣超（億元）", _fmt_signed(inst.trust_net_bn, 2), inst_ref, _streak(inst.trust_streak_days, inst.trust_net_bn)),
        _row("上市自營商買賣超（億元）", _fmt_signed(inst.dealer_net_bn, 2), inst_ref, "—"),
        _row("上市三大法人合計（億元）", _fmt_signed(inst.total_net_bn, 2), inst_ref, "—"),
        _row("外資台指期淨未平倉（口）", _fmt_signed(futures.foreign_tx_net_oi), futures_ref,
             format_futures_oi_change(futures.foreign_tx_net_oi, futures.foreign_tx_oi_change)),
        _row("上市融資餘額（億元）", _fmt_num(margin.margin_balance_bn), margin_ref, _fmt_signed(margin.margin_change_bn, 2)),
        _row("上市融券餘額（張）", format_short_lots(margin.short_balance_shares), margin_ref,
             format_short_lots(margin.short_change_shares, signed=True)),
        "",
        f"- **籌碼狀態｜{chips.chips_regime}**：{chips.institutional_summary}",
        f"- **外資未平倉**：{chips.futures_oi_assessment}",
        f"- **信用交易**：{chips.margin_retail_sentiment}",
        f"- **上市櫃強弱**：{chips.otc_vs_taiex_breadth}",
        f"- **異常旗標**：{'、'.join(snapshot.anomaly_flags) or '無'}",
        *(f"- {signal}" for signal in chips.key_chip_signals if signal not in snapshot.anomaly_flags),
        *(["- **籌碼資料缺口**：" + "；".join(chips.data_gaps)] if chips.data_gaps else []),
    ]
    return _NEGATIVE_STREAK.sub(r"\1 ", "\n".join(lines))


def _render_supply(snapshot: MarketSnapshot, supply: SupplyChainOutput, heading: str) -> str:
    tw = snapshot.tw_market
    lines = [
        f"## {heading}", "",
        f"**{supply.ai_chain_regime}**｜{supply.core_theme_summary}", "",
        "| 次族群 | 強弱 | 相對領先 | 相對落後 | 觀察 |",
        "|---|---|---|---|---|",
        *(_row(
            sector.subsector, sector.momentum_bias, "、".join(sector.leaders) or "—",
            "、".join(sector.laggards) or "—", sector.driver_note,
        ) for sector in supply.subsector_breakdown),
    ]
    for title, quotes in (("台股 AI 供應鏈報價", tw.ai_supply_chain), ("核心 ETF 報價", tw.core_etfs)):
        lines.extend([
            "", f"### {title}", "",
            "| 代號 | 名稱 | 收盤（元） | 漲跌幅 | 日期 | 來源 | 櫃買三大法人淨股數 |",
            "|---|---|---:|---:|---|---|---:|",
            *(_row(
                q.ticker, q.name, _fmt_num(q.close), _fmt_pct(q.change_pct),
                q.as_of_date or "N/A", q.source,
                _fmt_signed(tw.otc_institutional_net_shares.get(q.ticker.split(".")[0]))
                if q.ticker.endswith(".TWO") else "—",
            ) for q in quotes.values()),
        ])
        if not quotes:
            lines.extend(["", "本次無可用報價資料。"])
    lines.extend(["", "### MOPS 焦點重訊", ""])
    lines.extend(
        [f"- {a.date_tst}｜{a.category}｜{_cell(a.company)}（{a.code}）｜{_cell(a.subject)}" for a in tw.mops_highlights]
        or ["- 本次無可引用的追蹤標的公告。"]
    )
    if supply.watch_stocks:
        lines.append("- **研究觀察標的**：" + "、".join(supply.watch_stocks))
    if supply.data_gaps:
        lines.append("- **產業資料缺口**：" + "；".join(supply.data_gaps))
    return "\n".join(lines)


def _render_strategies(strategy: BudgetStrategyOutput) -> str:
    lines = [
        "## 三套預算內投資策略（研究試算）", "", strategy.overall_stance, "",
        "金額以新台幣計。手續費按整張與零股訂單分開估算，賣出成本以試算價及設定稅率計算。",
        "停損回撤為試算價跌至情境價位的價差，實際損失受成交費用、跳空與滑價影響。",
    ]
    for plan in strategy.plans:
        blueprint = plan.blueprint
        score = blueprint.feasibility
        lines.extend([
            "", f"### {blueprint.title}｜{blueprint.style_label}", "",
            f"- **綜合可行率 {score.total_score}/100**（F1 趨勢與籌碼 {score.f1_trend_chips}/30、"
            f"F2 估值與流動性 {score.f2_valuation_liquidity}/25、F3 預算效率 {score.f3_budget_efficiency}/25、"
            f"F4 風險報酬 {score.f4_risk_reward}/20）｜{score.rationale}",
            f"- **市場適配**：{blueprint.market_condition_fit}",
            f"- **核心邏輯**：{blueprint.core_thesis}",
            f"- **停損紀律**：{blueprint.stop_loss_discipline}",
            f"- **失效條件**：{blueprint.invalidated_if}",
            "", "| 研究標的 | 目標權重 | 停損幅度 | 獲利情境幅度 | 價格觀察 |",
            "|---|---:|---:|---:|---|",
            *(_row(
                f"{a.code} {a.name}", f"{a.target_weight_pct:g}%", f"{a.stop_loss_pct:g}%",
                f"{a.take_profit_pct:g}%", a.entry_note,
            ) for a in blueprint.allocations),
        ])
        for tier in plan.tiers:
            lines.extend([
                "", f"#### {tier.label}｜{tier.budget_twd:,} 元", "",
                f"投入 {tier.total_invested_twd:,} 元（含買入手續費 {tier.total_buy_fee_twd:,} 元），"
                f"現金保留 {tier.cash_reserve_twd:,} 元，使用率 {tier.utilization_pct:.2f}%，"
                f"停損情境估計回撤 {tier.estimated_max_loss_twd:,} 元。", "",
                "| 標的 | 試算價 | 類型 | 整張 | 零股 | 總股數 | 成交額 | 買入費 | 投入成本 | 估計賣出成本 | 實際權重 | 停損價 | 停損回撤 |",
                "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
                *(_row(
                    f"{p.code} {p.name}", f"{p.unit_price_twd:,.2f}" if p.unit_price_twd else "N/A", p.order_mode,
                    str(p.whole_lots), str(p.odd_shares), f"{p.total_shares:,}", f"{p.gross_amount_twd:,}",
                    f"{p.buy_fee_twd:,}", f"{p.total_cost_twd:,}", f"{p.est_sell_cost_twd:,}",
                    f"{p.actual_weight_pct:.2f}%", f"{p.stop_loss_price_twd:,.2f}" if p.total_shares else "—",
                    f"{p.est_stop_loss_twd:,}",
                ) for p in tier.positions),
                *(f"- {warning}" for warning in tier.warnings),
            ])
    lines.extend(["", *(f"- {note}" for note in strategy.compliance_notes)])
    return "\n".join(lines)


def render_postmarket_markdown(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    us_linkage: USLinkageOutput,
    tw_chips: TWChipsOutput,
    supply_chain: SupplyChainOutput,
    report: DailyReportSchema,
    strategy_output: BudgetStrategyOutput | None,
    news_bundle: list[NewsItem],
    *,
    audit_summary: AuditSummary | None = None,
    recent_alerts: list[AlertEventRecord] | None = None,
) -> str:
    if snapshot.data_status == "UNASSESSABLE":
        return render_unassessable_markdown(run_meta, snapshot, recent_alerts=recent_alerts)
    tw = snapshot.tw_market
    taiex = snapshot.tw_benchmarks.get("^TWII") or tw.taiex_index
    otc = tw.otc_index
    heading = f"# 📊 台股盤後覆盤與籌碼策略日報｜{run_meta.trade_date_tst}"
    if run_meta.is_mock:
        heading += "（模擬驗證示範）"
    lines = [heading, "", f"> 產出時間 {run_meta.generated_at_tst} TST", f"> **資料日期**｜{market_data_dates(snapshot)}"]
    lines.append(f"> **RSS 來源健康**｜{rss_health_detail(snapshot)}")
    lines.extend(_audit_metadata(audit_summary))
    if run_meta.is_llm_degraded:
        lines.insert(0, LLM_DEGRADED_MARKER)
        lines.append(f"> **⚠️ LLM 降級模式**｜{run_meta.llm_degraded_reason or '本次以市場快照及規則產出。'}")
    if snapshot.data_gaps:
        lines.append("> **資料缺口**｜" + "；".join(snapshot.data_gaps))
    lines.extend(_recent_alert_lines(recent_alerts))
    lines.extend([
        "", "## 一句話定調", "", report.one_line_tw_opening_bias,
        f"- 加權 {_fmt_num(taiex.close if taiex else None)} 點，{_fmt_pct(taiex.change_pct if taiex else None)}"
        f"（{taiex.as_of_date if taiex and taiex.as_of_date else '日期暫缺'}）｜"
        f"成交值 {_fmt_num(tw.taiex_turnover_bn)} 億元"
        f"（{tw.taiex_index.as_of_date if tw.taiex_index and tw.taiex_index.as_of_date else '日期暫缺'}）｜"
        f"櫃買 {_fmt_num(otc.close if otc else None)} 點，{_fmt_pct(otc.change_pct if otc else None)}"
        f"（{otc.as_of_date if otc and otc.as_of_date else '日期暫缺'}）",
        f"- **動盪風險燈號**｜{ALERT_EMOJI_MAP[report.alert_level]} {report.alert_level} {report.regime_label}｜TSI {report.tsi_score}/100",
        f"- **跨市場參考**｜{us_linkage.sox_and_ai_summary}",
        f"- **關鍵變數**｜{report.key_conflict_or_watchpoint}",
        "", "## 跨市場參考快照（唯一權威數值表）", "", _render_snapshot_table(snapshot, postmarket=True),
        "", _render_chips(snapshot, tw_chips, "台股籌碼透視"),
        "", _render_supply(snapshot, supply_chain, "台股 AI 供應鏈與核心 ETF 報價強弱表"),
        "", "## 隔日三情境劇本", "",
        "| 情境 | 觸發條件 | 可能盤勢 | 觀察指標與族群 |",
        "|---|---|---|---|",
        *(_row(s.scenario_type, s.trigger_condition, s.expected_behavior, s.watch_indicators_and_sectors)
          for s in report.scenarios),
        "", *(f"- {point}" for point in report.next_day_watchpoints),
    ])
    if strategy_output is not None:
        lines.extend(["", _render_strategies(strategy_output)])
    body = _NEGATIVE_STREAK.sub(r"\1 ", "\n".join(lines))
    return "\n".join([
        body, "", "## 資料來源與免責聲明", "",
        "- 台灣證券交易所（TWSE）、證券櫃檯買賣中心（TPEx）、臺灣期貨交易所（TAIFEX）、公開資訊觀測站（MOPS）、Yahoo Finance。各行情日期見表列。",
        _render_news_index(body, news_bundle, us_linkage),
        "",
        "> *免責聲明：本報告與預算試算僅供財經教育及研究參考。個別情境的假設及試算結果不構成投資建議、獲利保證或買賣依據。*",
        "",
    ])


def save_report_markdown(content: str, trade_date_tst: str, mode: str = "premarket") -> Path:
    """Write rendered Markdown to reports/YYYY/MM/YYYY-MM-DD-{mode}.md."""
    out_path = report_output_path(trade_date_tst, mode)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path


def weekly_eval_output_path(week_label: str) -> Path:
    return guarded_paper_report_path(REPORTS_DIR, week_label)


def render_weekly_eval_markdown(run_meta: RunMetadata, report_data: PaperEvalSummary) -> str:
    def table(groups: dict[str, PaperEvalStats], labels: dict[str, str]) -> list[str]:
        return [
            _row("組別", "1 日樣本", "5 日結案", "1 日勝率", "5 日勝率", "1 日均報酬", "5 日均報酬",
                 "5 日停損率", "平均最大盤中回撤", "風報比"),
            _row(*(["---"] * 10)),
            *[
                _row(
                    labels.get(key, key), str(stats.sample_count), str(stats.completed_5d_count),
                    _fmt_pct(stats.win_rate_1d_pct), _fmt_pct(stats.win_rate_5d_pct),
                    _fmt_pct(stats.avg_return_1d_pct), _fmt_pct(stats.avg_return_5d_pct),
                    _fmt_pct(stats.stop_loss_rate_pct), _fmt_pct(stats.avg_max_drawdown_pct),
                    _fmt_num(stats.reward_risk_ratio),
                ) for key, stats in groups.items()
            ],
        ]

    lines = [
        f"# 台股策略紙上績效週報｜{report_data.week_label}", "",
        f"統計期間：{report_data.window_start} 至 {report_data.as_of_date}（臺灣時間）",
        f"產出時間：{run_meta.generated_at_tst}（臺灣時間）",
        f"樣本：{report_data.sample_count} 筆取得 1 日結果，{report_data.completed_5d_count} 筆已結案。", "",
    ]
    if run_meta.is_mock:
        lines += ["本次使用離線模擬資料。", ""]
    if not report_data.sample_count:
        lines += ["統計期間內尚無有效回測樣本。", ""]
    lines += [
        "## 依策略風格", "", *table(report_data.by_strategy, STRATEGY_LABELS), "",
        "## 依 TSI 區間", "", *table(report_data.by_tsi_band, {}), "",
        "## A8 校準建議", "",
        *(f"- {tip}" for tip in report_data.calibration_suggestions),
    ]
    if not report_data.calibration_suggestions:
        lines.append("目前未達調整門檻。")
    if report_data.data_gaps:
        lines += ["", "## 行情缺口", "", *(f"- {gap}" for gap in report_data.data_gaps)]
    lines += [
        "", "## 計算口徑", "",
        "以參考價進場，依策略目標權重計算次 1 日與次 5 日淨報酬，現金部位報酬為 0%。"
        "買賣手續費各 0.1425%，賣出證交稅為現股 0.3%、ETF 0.1%。"
        "觸及停損時取開盤價與停損價較低者，並鎖定其後的結算價。"
        "最大盤中回撤以每日低點估值相對初始淨值計算。", "",
        f"> {PAPER_DISCLAIMER}", "",
    ]
    return "\n".join(lines)


def save_weekly_eval_markdown(content: str, week_label: str) -> Path:
    path = weekly_eval_output_path(week_label)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def alert_output_path(detected_at_tst: str, alert_level: str, event_slug: str) -> Path:
    detected = datetime.strptime(detected_at_tst, "%Y-%m-%d %H:%M")
    if detected.strftime("%Y-%m-%d %H:%M") != detected_at_tst:
        raise ValueError("无效的警讯时间")
    relative = f"reports/alerts/{detected:%Y/%m/%Y-%m-%d-%H%M}-{alert_level}-{event_slug}.md"
    if not SENTINEL_REPORT_PATH.fullmatch(relative):
        raise ValueError("无效的警讯路径")
    path = REPORTS_DIR.joinpath(*relative.split("/")[1:])
    if path.resolve() != REPORTS_DIR.resolve().joinpath(*relative.split("/")[1:]):
        raise ValueError("警讯路径不得经过符号链接")
    return path


def sentinel_tsi_rows(alert: SentinelAlertSchema) -> tuple[tuple[str, int, int], ...]:
    tsi = alert.tsi_breakdown
    return (
        ("D1 跨市場價格衝擊", tsi.d1_market_pricing, 30),
        ("D2 事件系統性影響", tsi.d2_systemic_impact, 25),
        ("D3 台股與 AI 傳導", tsi.d3_tw_ai_directness, 20),
        ("D4 來源證實程度", tsi.d4_source_credibility, 15),
        ("D5 突發性與預期差", tsi.d5_surprise_factor, 10),
    )


def _alert_text(value: str) -> str:
    # 将模型和 RSS 内容作为普通文本嵌入，避免生成 HTML 或链接。
    value = " ".join(value.split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_{}\[\]#|!])", r"\\\1", value)


def render_sentinel_alert_markdown(
    run_meta: RunMetadata, snapshot: MarketSnapshot, alert: SentinelAlertSchema, news_bundle: list[NewsItem],
) -> str:
    emoji = ALERT_EMOJI_MAP[alert.alert_level]
    level = f"{alert.alert_level} {alert.regime_label}"
    update = "【更新升級】" if alert.is_escalation_update else ""
    lines = [
        f"# {update}{emoji} 【市場動盪即時警訊｜{alert.alert_level}】{_alert_text(alert.headline)}",
        "",
        f"- **觸發時間**：{alert.detected_at_tst}（TST）",
        f"- **動盪風險指數（TSI）**：**{alert.tsi_score} / 100**（{level}）",
        f"- **事件分類**：{alert.category}｜**證實程度**：{alert.verification_status}",
        f"- **跨市場價格驗證**：{_alert_text(alert.market_pricing_confirmation)}",
    ]
    if run_meta.is_mock:
        lines.append("- **資料類型**：離線模擬")
    if alert.is_escalation_update:
        lines.append(f"- **升級原因**：{_alert_text(alert.escalation_reason)}")
    for gap in market_data_gaps(snapshot):
        lines.append(f"- **資料缺口**：{_alert_text(gap)}")
    lines.extend(["", "| TSI 維度 | 分數 | 滿分 |", "|---|---:|---:|"])
    lines.extend(f"| {label} | {score} | {maximum} |" for label, score, maximum in sentinel_tsi_rows(alert))

    quotes = snapshot.us_indices | snapshot.macro_indicators | snapshot.us_tech_bellwethers | snapshot.tw_benchmarks
    if quotes:
        lines.extend(["", "| 跨市場標的 | 價格／指數 | 漲跌幅 | 行情日期 |", "|---|---:|---:|---|"])
        for ticker, item in quotes.items():
            close = f"{item.close:,.4f}".rstrip("0").rstrip(".") if item.close is not None else "—"
            move = f"{item.change_pct:+.2f}%" if item.change_pct is not None else "—"
            lines.append(f"| {_alert_text(ticker)} | {close} | {move} | {item.as_of_date or '—'} |")

    lines.extend([
        "", "## 1. 發生了什麼事（事實摘要）", _alert_text(alert.verified_fact_summary),
        "", "## 2. 傳導至台股的三步路徑",
        f"1. **國際跨資產反應**：{_alert_text(alert.step1_global)}",
        f"2. **美股科技與匯率連動**：{_alert_text(alert.step2_us_tech_fx)}",
        f"3. **台股受衝擊／相對避險族群**：{_alert_text(alert.step3_tw_impact)}",
        "", "## 3. 接下來 24 小時關鍵觀察指標",
    ])
    lines.extend(f"- {_alert_text(item)}" for item in alert.watch_metrics_24h or ["持續觀察跨市場波動與官方發布。"])
    if alert.alert_level == "L4":
        lines.extend(["", "### 風險應變與避險資產連動觀察"])
        lines.extend(f"- {_alert_text(item)}" for item in alert.hedge_and_response_notes or ["追蹤美元、美債與原油連動。"])

    lines.extend(["", "## 4. 原始權威來源"])
    sources = []
    for item in news_bundle:
        if item.source_id not in alert.cited_source_ids:
            continue
        try:
            url = urlsplit(item.url)
        except ValueError:
            continue
        if url.scheme in ("http", "https") and url.hostname and not url.username:
            link = quote(item.url, safe=":/?#[]@!$&'*+,;=%")
            title = "原始報導" if _has_compliance_promise(item.title) else item.title
            sources.append(f"- {item.source_id} [{_alert_text(title)}](<{link}>)（{_alert_text(item.published_at_tst)}）")
    lines.extend(sources or ["- 暫無可索引的已引用來源。"])
    lines.extend(["", "> 本警訊僅供市場研究與風險觀察，不構成投資建議。", ""])
    return "\n".join(lines)


def save_sentinel_alert_markdown(content: str, detected_at_tst: str, alert_level: str, event_slug: str) -> Path:
    path = alert_output_path(detected_at_tst, alert_level, event_slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path
