"""Jinja2 Markdown renderer matching 05-report-and-alert-templates.md."""

from __future__ import annotations

from pathlib import Path

from jinja2 import Template

from src.config_loader import REPORTS_DIR
from src.schemas.market import MarketSnapshot, NewsItem, QuoteSnapshot, RunMetadata
from src.schemas.reports import DailyReportSchema, USLinkageOutput

ALERT_EMOJI_MAP = {
    "L0": "🟢",
    "L1": "🔵",
    "L2": "🟡",
    "L3": "🟠",
    "L4": "🔴",
}

LLM_DEGRADED_MARKER = "<!-- yfinancial:llm_degraded -->"

PREMARKET_TEMPLATE = Template(
    """{% if run_meta.is_llm_degraded %}{{ llm_degraded_marker }}
{% endif %}# 台股盤前美股連動早報｜{{ run_meta.trade_date_tst }}{% if run_meta.is_mock %}（模擬驗證示範）{% elif run_meta.is_llm_degraded %}（⚠️ LLM 降級模式）{% endif %}

> **動盪風險燈號**：{{ alert_emoji }} **{{ report.alert_level }} {{ report.regime_label }}**（TSI：{{ report.tsi_score }} / 100）  
> **產出時間**：{{ run_meta.generated_at_tst }} (TST)｜**資料健康狀態**：{{ data_health_badge }}  
> **管線階段**：{% if run_meta.is_llm_degraded %}⚠️ LLM 降級規則模式（真實行情與新聞快照 → 確定性規則合成器 → A7 排版推播官）{% else %}Phase 1 MVP（A1 美股連動分析師 → A5 首席策略合成官 → A7 排版推播官）{% endif %}
{% if run_meta.is_llm_degraded %}
> **⚠️ LLM 降級原因**：{{ run_meta.llm_degraded_reason or "Gemini ADK 暫時不可用，改以真實數據搭配規則引擎產出" }}（恢復正式 LLM 後重跑將自動覆蓋本檔）
{% endif %}
{% if snapshot.data_gaps %}
> **⚠️ 資料降級揭露**：{{ snapshot.data_gaps | join("；") }}
{% endif %}

---

## 一、30 秒核心摘要（Executive TL;DR）
- **隔夜美股定調**：{{ report.one_line_us_summary }}
- **台股開盤牽引**：{{ report.one_line_tw_opening_bias }}
- **今日最大變數／訊號衝突**：{{ report.key_conflict_or_watchpoint }}

---

## 二、美股科技權值與跨市場快照（唯一權威數值表）

| 指標 / 標的 | 最新收盤 | 單日漲跌 | 關鍵備註 / 異常旗標 |
|---|---:|---:|---|
{% for row in snapshot_rows -%}
| {{ row.label }} | {{ row.close }} | {{ row.change }} | {{ row.note }} |
{% endfor %}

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

## 六、資料來源索引與免責聲明
{% if news_bundle -%}
{% for item in news_bundle[:12] -%}
- `[{{ item.source_id }}]` [{{ item.title }}]({{ item.url }})（{{ item.source_name }}，{{ item.published_at_tst }} TST）
{% endfor %}
{% else -%}
- 本次執行無新增外部 RSS 新聞條目，報告以跨市場快照數據為主。
{% endif %}

> *免責聲明：本報告由自動化 AI 團隊彙整公開資料生成，僅供財經研究參考，不構成任何投資建議、獲利保證或買賣依據。*
"""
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


def _build_snapshot_rows(snapshot: MarketSnapshot) -> list[dict[str, str]]:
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

    return [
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
            "label": "台灣加權指數前收 (`^TWII`)",
            "close": _fmt_num(twii.close if twii else None),
            "change": _fmt_pct(twii.change_pct if twii else None),
            "note": twii.as_of_date or "前一日台股基準" if twii else "資料暫缺",
        },
    ]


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
    return LLM_DEGRADED_MARKER in head


def render_premarket_markdown(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    us_linkage: USLinkageOutput,
    report: DailyReportSchema,
    news_bundle: list[NewsItem],
) -> str:
    """Render the complete premarket Markdown report."""
    health_badge = "🟢 全部來源正常" if snapshot.data_status == "HEALTHY" else "🟡 部分來源降級（已標註）"
    return PREMARKET_TEMPLATE.render(
        run_meta=run_meta,
        snapshot=snapshot,
        us_linkage=us_linkage,
        report=report,
        news_bundle=news_bundle,
        alert_emoji=ALERT_EMOJI_MAP.get(report.alert_level, "🔵"),
        data_health_badge=health_badge,
        snapshot_rows=_build_snapshot_rows(snapshot),
        fmt_pct=_fmt_pct,
        llm_degraded_marker=LLM_DEGRADED_MARKER,
    )


def save_report_markdown(content: str, trade_date_tst: str, mode: str = "premarket") -> Path:
    """Write rendered Markdown to reports/YYYY/MM/YYYY-MM-DD-{mode}.md."""
    out_path = report_output_path(trade_date_tst, mode)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path
