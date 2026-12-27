"""Discord Embed and Telegram Bot webhook publishers with retry and length guards."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any

import httpx

from src.config_loader import CACHE_DIR, AppSettings, get_http_trust_env
from src.publishers.markdown_renderer import ALERT_EMOJI_MAP, sentinel_tsi_rows
from src.publishers.market_disclosure import (
    BUDGET_PAUSED, UNASSESSABLE_LABEL, market_data_dates, market_data_gaps, rss_health_detail,
)
from src.schemas.market import MarketSnapshot, RunMetadata
from src.schemas.paper_eval import PAPER_DISCLAIMER, STRATEGY_LABELS, PaperEvalSummary
from src.schemas.reports import DailyReportSchema, NotificationResult
from src.schemas.sentinel import SentinelAlertSchema
from src.schemas.strategy import BudgetStrategyOutput, ExpandedStrategyPlan

logger = logging.getLogger(__name__)

DISCORD_COLOR_MAP = {
    "L0": 0x2ECC71,
    "L1": 0x3498DB,
    "L2": 0xF1C40F,
    "L3": 0xE67E22,
    "L4": 0xE74C3C,
}


class _WebhookDeliveryError(RuntimeError):
    """A delivery failure whose message is safe to record."""


def _error_label(exc: Exception) -> str:
    return str(exc) if isinstance(exc, _WebhookDeliveryError) else type(exc).__name__


def _pct(val: float | None) -> str:
    return f"{val:+.2f}%" if val is not None else "N/A"


def _num(val: float | None, decimals: int = 2) -> str:
    return f"{val:,.{decimals}f}" if val is not None else "N/A"


def _chars(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _clip(text: str, limit: int) -> str:
    if _chars(text) <= limit:
        return text
    prefix = text.encode("utf-16-le")[:2 * (limit - 1)].decode("utf-16-le", errors="ignore")
    return prefix + "…"


def _brief_title(run_meta: RunMetadata) -> str:
    return "台股盤後日報" if run_meta.mode == "postmarket" else "台股盤前早報"


def _tw_brief(snapshot: MarketSnapshot) -> str:
    tw = snapshot.tw_market
    inst = tw.institutional
    oi = tw.futures.foreign_tx_net_oi
    flows = [
        f"{label} {amount:+,.2f}" for label, amount in (
            ("外資", inst.foreign_net_bn), ("投信", inst.trust_net_bn),
            ("自營商", inst.dealer_net_bn), ("合計", inst.total_net_bn),
        ) if amount is not None
    ]
    lines = []
    if flows:
        lines.append(f"• 上市法人（億元，{inst.trade_date or '日期暫缺'}）｜" + "、".join(flows))
    if oi is not None:
        lines.append(f"• 外資台指期淨未平倉 {oi:+,} 口（{tw.futures.trade_date or '日期暫缺'}）")
    return "\n".join(lines)


def _tw_close_brief(snapshot: MarketSnapshot) -> str:
    tw = snapshot.tw_market
    taiex = snapshot.tw_benchmarks.get("^TWII") or tw.taiex_index
    otc = tw.otc_index
    return (
        f"• 加權 {_num(taiex.close if taiex else None)} 點（{_pct(taiex.change_pct if taiex else None)}）"
        f"｜櫃買 {_num(otc.close if otc else None)} 點（{_pct(otc.change_pct if otc else None)}）"
        f"｜成交值 {_num(tw.taiex_turnover_bn)} 億元"
    )


def _strategy_brief(plan: ExpandedStrategyPlan, all_tiers: bool) -> str:
    blueprint = plan.blueprint
    lines = [f"可行率 {blueprint.feasibility.total_score}/100"]
    tiers = plan.tiers if all_tiers else plan.tiers[:1]
    for tier in tiers:
        units = "、".join(f"{p.code} {p.total_shares:,} 股" for p in tier.positions if p.total_shares)
        lines.append(f"{tier.label}（{tier.budget_twd:,} 元）｜{units or '保留現金'}")
    lines.append("停損紀律｜" + _clip(blueprint.stop_loss_discipline, 150))
    return "\n".join(lines)


def _enforce_embed_limits(embeds: list[dict[str, Any]]) -> None:
    fields = []
    header_chars = 0
    for embed in embeds:
        embed["title"] = _clip(embed["title"], 256)
        header_chars += _chars(embed["title"])
        if "footer" in embed:
            embed["footer"]["text"] = _clip(embed["footer"]["text"], 160)
            header_chars += _chars(embed["footer"]["text"])
        for field in embed["fields"]:
            field["name"] = _clip(field["name"], 120)
            header_chars += _chars(field["name"])
            fields.append(field)
    value_limit = min(1024, (5800 - header_chars) // len(fields))
    for field in fields:
        field["value"] = _clip(field["value"] or "—", value_limit)


def build_discord_payload(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema | None,
    report_url: str = "",
    strategy_output: BudgetStrategyOutput | None = None,
) -> dict[str, Any]:
    """Build a Discord Webhook Embed payload safely within Discord limits."""
    data_fields = [
        {"name": "資料日期", "value": market_data_dates(snapshot), "inline": False},
        {"name": "RSS 來源健康", "value": rss_health_detail(snapshot), "inline": False},
        {"name": "資料缺口", "value": "\n".join(market_data_gaps(snapshot)) or "無", "inline": False},
    ]
    if snapshot.data_status == "UNASSESSABLE":
        fields = [*data_fields, {"name": "定額試算", "value": BUDGET_PAUSED, "inline": False}]
        if report_url:
            fields.append({"name": "完整報告", "value": f"[查看 Markdown 報告]({report_url})", "inline": False})
        embeds = [{
            "title": f"⚠️ {_brief_title(run_meta)}｜{run_meta.trade_date_tst}｜{UNASSESSABLE_LABEL}",
            "color": 0x95A5A6,
            "fields": fields,
        }]
        _enforce_embed_limits(embeds)
        return {"embeds": embeds}
    assert report is not None
    emoji = ALERT_EMOJI_MAP.get(report.alert_level, "🔵")
    color = DISCORD_COLOR_MAP.get(report.alert_level, 0x3498DB)
    sox = snapshot.us_indices.get("^SOX")
    nvda = snapshot.us_tech_bellwethers.get("NVDA")
    tsm = snapshot.us_tech_bellwethers.get("TSM")
    us10y = snapshot.macro_indicators.get("^TNX")
    vix = snapshot.macro_indicators.get("^VIX")
    fx = snapshot.macro_indicators.get("TWD=X")

    base_sc = report.scenarios[0]
    risk_sc = report.scenarios[2]

    snapshot_lines = (
        f"• 費半 SOX：{_pct(sox.change_pct if sox else None)}｜NVDA：{_pct(nvda.change_pct if nvda else None)}\n"
        f"• TSM ADR：{_pct(tsm.change_pct if tsm else None)}（溢折價 {_pct(snapshot.tsm_adr.premium_pct)}）\n"
        f"• US10Y：{_num(us10y.close if us10y else None)}%｜VIX：{_num(vix.close if vix else None)}｜USD/TWD：{_num(fx.close if fx else None, 3)}"
    )
    chips = _tw_brief(snapshot)
    if chips:
        snapshot_lines += "\n" + chips
    if run_meta.mode == "postmarket":
        snapshot_lines = _tw_close_brief(snapshot) + "\n" + snapshot_lines

    fields = [
        {
            "name": "📌 核心摘要",
            "value": f"{report.one_line_us_summary}\n{report.one_line_tw_opening_bias}"[:1000],
            "inline": False,
        },
        {
            "name": "📊 美股連動與台股籌碼" if chips else "📊 美股連動快照",
            "value": snapshot_lines[:1000],
            "inline": False,
        },
        {
            "name": "⚠️ 最大變數與衝突",
            "value": report.key_conflict_or_watchpoint[:1000],
            "inline": False,
        },
        {
            "name": "🧭 基準 vs. 風險情境",
            "value": (
                f"**基準**：{base_sc.expected_behavior}\n"
                f"**風險**：{risk_sc.trigger_condition}"
            )[:1000],
            "inline": False,
        },
    ]
    if run_meta.is_llm_degraded:
        fields.insert(
            0,
            {
                "name": "⚠️ LLM 降級模式（真實數據＋規則引擎）",
                "value": (
                    run_meta.llm_degraded_reason
                    or "Gemini ADK 暫時不可用，本次以真實市場快照搭配確定性規則引擎生成。"
                )[:1000],
                "inline": False,
            },
        )
    fields.extend(data_fields)
    if report_url:
        fields.append(
            {
                "name": "🔗 完整報告",
                "value": f"[查看 GitHub 完整 Markdown 報告]({report_url})",
                "inline": False,
            }
        )

    title_suffix = " [⚠️ LLM 降級]" if run_meta.is_llm_degraded else ""
    embeds = [{
        "title": f"{emoji} {_brief_title(run_meta)}｜{run_meta.trade_date_tst}{title_suffix}（{report.alert_level} {report.regime_label}｜TSI {report.tsi_score}）",
        "color": color,
        "fields": fields,
        "footer": {"text": f"產出於 {run_meta.generated_at_tst} TST｜純研究彙整，非投資建議"},
    }]
    if strategy_output is not None:
        embeds.append({
            "title": "💼 預算內高可行率策略（3 萬 / 20 萬 / 100 萬｜嚴禁槓桿與當沖）",
            "color": color,
            "fields": [
                {"name": plan.blueprint.title or plan.blueprint.style_label or "研究情境",
                 "value": _strategy_brief(plan, all_tiers=True), "inline": False}
                for plan in strategy_output.plans
            ],
        })
    _enforce_embed_limits(embeds)
    return {"embeds": embeds}


def build_telegram_message(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema | None,
    report_url: str = "",
) -> str:
    """Build a concise Telegram push message safely under Telegram's 4096-char limit."""
    data_dates = f"資料日期｜{market_data_dates(snapshot)}"
    rss_health = f"RSS 來源健康｜{_clip(rss_health_detail(snapshot), 350)}"
    data_gaps = "\n".join(market_data_gaps(snapshot)) or "無"
    if snapshot.data_status == "UNASSESSABLE":
        lines = [
            f"⚠️【{_brief_title(run_meta)}｜{run_meta.trade_date_tst}】{UNASSESSABLE_LABEL}",
            data_dates,
            rss_health,
            BUDGET_PAUSED,
            "資料缺口",
            _clip(data_gaps, 2800),
        ]
        if report_url:
            lines.append(f"🔗 完整報告：{report_url}")
        return _clip("\n".join(lines), 3900)
    assert report is not None
    emoji = ALERT_EMOJI_MAP.get(report.alert_level, "🔵")
    sox = snapshot.us_indices.get("^SOX")
    nvda = snapshot.us_tech_bellwethers.get("NVDA")
    tsm = snapshot.us_tech_bellwethers.get("TSM")
    us10y = snapshot.macro_indicators.get("^TNX")
    vix = snapshot.macro_indicators.get("^VIX")
    fx = snapshot.macro_indicators.get("TWD=X")
    base_sc = report.scenarios[0]

    title_tag = "｜⚠️ LLM 降級模式" if run_meta.is_llm_degraded else ""
    lines = [
        f"{emoji}【{_brief_title(run_meta)}｜{run_meta.trade_date_tst}{title_tag}】TSI: {report.tsi_score} ({report.alert_level} {_clip(report.regime_label, 40)})",
        data_dates,
        rss_health,
        f"資料缺口｜{_clip(data_gaps, 950)}",
    ]
    if run_meta.is_llm_degraded:
        lines.append(
            f"⚠️ 降級說明：{_clip(run_meta.llm_degraded_reason, 280) or 'Gemini ADK 暫時不可用，改以真實快照＋規則引擎產出'}"
        )
    lines.extend([
        "",
        "📌 一句話定調",
        _clip(report.one_line_us_summary, 450),
        _clip(report.one_line_tw_opening_bias, 450),
        "",
        "📊 關鍵連動快照",
        *([_tw_close_brief(snapshot)] if run_meta.mode == "postmarket" else []),
        f"• 費半 SOX：{_pct(sox.change_pct if sox else None)}｜NVDA：{_pct(nvda.change_pct if nvda else None)}",
        f"• TSM ADR：{_pct(tsm.change_pct if tsm else None)}（溢折價 {_pct(snapshot.tsm_adr.premium_pct)}）",
        f"• US10Y：{_num(us10y.close if us10y else None)}%｜VIX：{_num(vix.close if vix else None)}｜USD/TWD：{_num(fx.close if fx else None, 3)}",
        _tw_brief(snapshot),
        "",
        "⚠️ 今日最大變數",
        _clip(report.key_conflict_or_watchpoint, 450),
        "",
        f"🧭 基準劇本：{_clip(base_sc.expected_behavior, 450)}",
    ])
    if report_url:
        lines.extend(["", f"🔗 完整報告：{report_url}"])
    lines.append("\n⚠️ 純財經資訊彙整與研究參考，非投資建議。")

    if report_url:
        link = f"\n🔗 完整報告：{report_url}"
        lines.remove(link[1:])
        return _clip("\n".join(lines), 3900 - _chars(link)) + link
    return _clip("\n".join(lines), 3900)


def build_telegram_messages(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema | None,
    report_url: str = "",
    strategy_output: BudgetStrategyOutput | None = None,
) -> list[str]:
    messages = [build_telegram_message(run_meta, snapshot, report, report_url)]
    if strategy_output is not None and snapshot.data_status != "UNASSESSABLE":
        sections = ["💼 預算配置研究試算｜" + run_meta.trade_date_tst]
        for plan in strategy_output.plans:
            sections.append(_clip(plan.blueprint.title, 90) + "\n" + _strategy_brief(plan, all_tiers=True))
        sections.append("以現股與 ETF 為範圍，僅供研究與教育用途。")
        messages.append(_clip("\n\n".join(sections), 3900))
    return messages


def _post_with_retry(
    url: str, payload: dict[str, Any], retries: int = 3, *, deadline: float | None = None,
) -> None:
    delay = 1.0
    with httpx.Client(timeout=10.0, trust_env=get_http_trust_env()) as client:
        for attempt in range(1, retries + 1):
            remaining = deadline - time.monotonic() if deadline is not None else 10.0
            if remaining <= 0:
                raise _WebhookDeliveryError("投遞時間預算已耗盡")
            try:
                resp = client.post(url, json=payload, timeout=min(10.0, remaining))
                resp.raise_for_status()
                return
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                label = f"HTTP {status}"
                if status != 429 and not 500 <= status < 600:
                    raise _WebhookDeliveryError(label) from None
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError) as exc:
                label = type(exc).__name__
            logger.warning("Webhook attempt %d/%d failed (%s).", attempt, retries, label)
            if attempt == retries or (deadline is not None and time.monotonic() + delay >= deadline):
                raise _WebhookDeliveryError(label)
            time.sleep(delay)
            delay *= 2


def send_notifications(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema | None,
    relative_report_path: str,
    dry_run: bool = False,
    strategy_output: BudgetStrategyOutput | None = None,
    *,
    report_commit_sha: str | None = None,
    report_sha256: str | None = None,
    delivery_dir: Path = CACHE_DIR / "notification-delivery",
    deadline: float | None = None,
) -> NotificationResult:
    """Push report summaries to configured Discord and/or Telegram endpoints."""
    report_url = (
        f"{settings.github_repo_url}/blob/{report_commit_sha or 'main'}/{relative_report_path}"
        if settings.github_repo_url
        else ""
    )
    if dry_run:
        logger.info("[DRY-RUN] Skipping live Discord/Telegram webhook delivery.")
        for text in build_telegram_messages(run_meta, snapshot, report, report_url, strategy_output):
            logger.info("[DRY-RUN] Telegram preview:\n%s", text)
        return NotificationResult(skip_reason="預覽模式")

    channels: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    if settings.discord_webhook_url:
        channels["Discord"] = (
            settings.discord_webhook_url,
            [build_discord_payload(run_meta, snapshot, report, report_url, strategy_output)],
        )
    if settings.telegram_bot_token and settings.telegram_chat_id:
        tg_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
        channels["Telegram"] = (tg_url, [
            {"chat_id": settings.telegram_chat_id, "text": text, "disable_web_page_preview": True}
            for text in build_telegram_messages(run_meta, snapshot, report, report_url, strategy_output)
        ])
    if not channels:
        return NotificationResult(skip_reason="未配置 Discord 或 Telegram")

    if report_sha256 is None:
        # Standalone callers can send directly from the report models without an archive.
        report_content = [
            relative_report_path,
            run_meta.model_dump(mode="json", exclude={"run_id"}),
            snapshot.model_dump(mode="json"),
            report.model_dump(mode="json") if report is not None else None,
            strategy_output.model_dump(mode="json") if strategy_output is not None else None,
        ]
        report_sha256 = sha256(json.dumps(report_content, sort_keys=True).encode("utf-8")).hexdigest()

    day = date.fromisoformat(run_meta.trade_date_tst).isoformat()
    return _deliver_logged(delivery_dir / f"{run_meta.mode}-{day}.sqlite3", report_sha256, channels, deadline)


def _deliver_logged(
    ledger: Path, report_sha256: str, channels: dict[str, tuple[str, list[dict[str, Any]]]],
    deadline: float | None,
) -> NotificationResult:
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(ledger)) as db:
            # Legacy rows lack a content identity and cannot confirm delivery of this report.
            db.execute(
                "CREATE TABLE IF NOT EXISTS report_deliveries ("
                "report_sha256 TEXT NOT NULL, channel TEXT NOT NULL, segment INTEGER NOT NULL, "
                "PRIMARY KEY (report_sha256, channel, segment))"
            )
            return _deliver_channels(db, report_sha256, channels, deadline)
    except (OSError, sqlite3.Error) as exc:
        return NotificationResult(status="failed", errors=[f"投遞狀態存取失敗：{type(exc).__name__}"])


def _deliver_channels(
    db: sqlite3.Connection, report_sha256: str,
    channels: dict[str, tuple[str, list[dict[str, Any]]]], deadline: float | None,
) -> NotificationResult:
    result = NotificationResult()
    completed: set[str] = set()
    any_delivery = False
    newly_delivered = False
    for channel, (url, messages) in channels.items():
        try:
            for segment, payload in enumerate(messages):
                delivery_key = (report_sha256, channel, segment)
                with db:
                    # Serialize this check/send/write across local CLI processes.
                    db.execute("BEGIN IMMEDIATE")
                    delivered = db.execute(
                        "SELECT 1 FROM report_deliveries WHERE report_sha256 = ? AND channel = ? AND segment = ?",
                        delivery_key,
                    ).fetchone()
                    if not delivered:
                        _post_with_retry(url, payload, deadline=deadline)
                        any_delivery = True
                        db.execute("INSERT INTO report_deliveries VALUES (?, ?, ?)", delivery_key)
                any_delivery = True
                newly_delivered |= not delivered
            completed.add(channel)
            logger.info("%s notification complete.", channel)
        except Exception as exc:
            result.errors.append(f"{channel} 第 {segment + 1} 段推播失敗：{_error_label(exc)}")

    result.discord_sent = "Discord" in completed
    result.telegram_sent = "Telegram" in completed
    if result.errors:
        result.status = "partial" if any_delivery else "failed"
    elif newly_delivered:
        result.status = "sent"
    else:
        result.skip_reason = "已完成本版本報告的所有已配置渠道"
    return result


def _sentinel_title(alert: SentinelAlertSchema) -> str:
    update = "【更新升級】" if alert.is_escalation_update else ""
    return f"{update}{ALERT_EMOJI_MAP[alert.alert_level]} 【市場動盪即時警訊｜{alert.alert_level}】{alert.headline}"


def _sentinel_quotes(snapshot: MarketSnapshot) -> str:
    quotes = snapshot.us_indices | snapshot.macro_indicators | snapshot.us_tech_bellwethers | snapshot.tw_benchmarks
    return "｜".join(
        f"{ticker} {_pct(quotes[ticker].change_pct)}"
        for ticker in ("^GSPC", "^SOX", "^VIX", "NQ=F", "TSM", "^TWII") if ticker in quotes
    )


def _sentinel_tsi(alert: SentinelAlertSchema) -> str:
    dimensions = "｜".join(f"{label} {score}/{maximum}" for label, score, maximum in sentinel_tsi_rows(alert))
    return f"TSI {alert.tsi_score}/100｜{alert.regime_label}\n{dimensions}"


def build_sentinel_discord_payload(
    run_meta: RunMetadata, snapshot: MarketSnapshot, alert: SentinelAlertSchema, report_url: str = "",
) -> dict[str, Any]:
    def field(name: str, value: str) -> dict[str, Any]:
        return {"name": name, "value": value or "待查證", "inline": False}

    fields = [
        field("TSI 五維", _sentinel_tsi(alert)),
        field("跨市場價格驗證", "\n".join(filter(None, (
            _clip(alert.market_pricing_confirmation, 700), _sentinel_quotes(snapshot),
        )))),
        field("傳導至台股的三步路徑", (
            f"1. {_clip(alert.step1_global, 320)}\n2. {_clip(alert.step2_us_tech_fx, 320)}\n"
            f"3. {_clip(alert.step3_tw_impact, 320)}"
        )),
        field("24 小時關鍵觀察", _clip("\n".join(alert.watch_metrics_24h), 850)),
    ]
    if alert.is_escalation_update:
        fields.append(field("升級原因", _clip(alert.escalation_reason, 300)))
    if alert.alert_level == "L4" and alert.hedge_and_response_notes:
        fields.append(field("避險資產連動觀察", _clip("\n".join(alert.hedge_and_response_notes), 700)))
    embed = {
        "title": _sentinel_title(alert),
        "description": (
            f"{alert.detected_at_tst}（TST）｜{alert.category}｜{alert.verification_status}\n"
            f"{_clip(alert.verified_fact_summary, 1100)}"
        ),
        "color": DISCORD_COLOR_MAP[alert.alert_level],
        "fields": fields,
        "footer": {"text": "僅供市場研究與風險觀察｜離線模擬" if run_meta.is_mock else "僅供市場研究與風險觀察"},
    }
    if report_url:
        embed["url"] = report_url
    _enforce_embed_limits([embed])
    payload: dict[str, Any] = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    if alert.alert_level == "L4":
        payload["content"] = "@here 🔴 【極端系統性衝擊警報｜L4】"
        payload["allowed_mentions"] = {"parse": ["everyone"]}
    return payload


def build_sentinel_telegram_message(
    run_meta: RunMetadata, snapshot: MarketSnapshot, alert: SentinelAlertSchema, report_url: str = "",
) -> str:
    lines = [
        _clip(_sentinel_title(alert), 250),
        f"{alert.detected_at_tst}（TST）｜{alert.category}｜{alert.verification_status}",
        _sentinel_tsi(alert),
        _sentinel_quotes(snapshot),
        f"事實摘要｜{_clip(alert.verified_fact_summary, 700)}",
        f"1. 國際跨資產｜{_clip(alert.step1_global, 320)}",
        f"2. 美股科技與匯率｜{_clip(alert.step2_us_tech_fx, 320)}",
        f"3. 台股傳導｜{_clip(alert.step3_tw_impact, 320)}",
        f"24 小時觀察｜{_clip('、'.join(alert.watch_metrics_24h), 450)}",
    ]
    if alert.is_escalation_update:
        lines.append(f"升級原因｜{_clip(alert.escalation_reason, 150)}")
    if alert.alert_level == "L4" and alert.hedge_and_response_notes:
        lines.append(f"避險資產觀察｜{_clip('、'.join(alert.hedge_and_response_notes), 300)}")
    if run_meta.is_mock:
        lines.append("離線模擬")
    lines.append("僅供市場研究與風險觀察")
    body = "\n".join(filter(None, lines))
    link = f"\n完整警訊｜{report_url}" if report_url else ""
    if _chars(link) >= 3900:
        link = ""
    return _clip(body, 3900 - _chars(link)) + link


def send_sentinel_notifications(
    settings: AppSettings, run_meta: RunMetadata, snapshot: MarketSnapshot, alert: SentinelAlertSchema,
    relative_report_path: str, dry_run: bool = False, *, report_commit_sha: str | None = None,
    report_sha256: str | None = None, delivery_dir: Path = CACHE_DIR / "notification-delivery",
    deadline: float | None = None,
) -> NotificationResult:
    if alert.alert_level not in ("L3", "L4") or alert.tsi_score < 60 or not alert.trigger_push_alert:
        return NotificationResult(skip_reason="TSI 未達推播門檻")
    if dry_run or run_meta.is_mock:
        return NotificationResult(skip_reason="預覽模式")
    report_url = (
        f"{settings.github_repo_url}/blob/{report_commit_sha or 'main'}/{relative_report_path}"
        if settings.github_repo_url else ""
    )
    channels: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    if settings.discord_webhook_url:
        channels["Discord"] = (
            settings.discord_webhook_url, [build_sentinel_discord_payload(run_meta, snapshot, alert, report_url)],
        )
    if settings.telegram_bot_token and settings.telegram_chat_id:
        channels["Telegram"] = (f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage", [{
            "chat_id": settings.telegram_chat_id,
            "text": build_sentinel_telegram_message(run_meta, snapshot, alert, report_url),
            "disable_web_page_preview": True,
        }])
    if not channels:
        return NotificationResult(skip_reason="未配置 Discord 或 Telegram")
    digest = report_sha256 or sha256(
        (relative_report_path + alert.model_dump_json()).encode("utf-8"),
    ).hexdigest()
    day = date.fromisoformat(run_meta.trade_date_tst).isoformat()
    return _deliver_logged(delivery_dir / f"sentinel-{day}.sqlite3", digest, channels, deadline)


def _weekly_eval_lines(run_meta: RunMetadata, summary: PaperEvalSummary) -> list[str]:
    lines = [
        f"評估日期｜{run_meta.trade_date_tst}（臺灣時間）",
        f"取得 1 日結果 {summary.sample_count} 筆｜5 日結案 {summary.completed_5d_count} 筆",
    ]
    for style, stats in summary.by_strategy.items():
        if stats.completed_5d_count:
            lines.append(
                f"{STRATEGY_LABELS[style]}｜5 日勝率 {_pct(stats.win_rate_5d_pct)}｜"
                f"平均淨報酬 {_pct(stats.avg_return_5d_pct)}"
            )
    if not summary.sample_count:
        lines.append("目前尚無有效回測樣本。")
    if summary.data_gaps:
        lines.append(f"行情缺口 {len(summary.data_gaps)} 項，詳見週報。")
    if run_meta.is_mock:
        lines.append("離線模擬")
    return lines


def build_weekly_eval_discord_payload(
    run_meta: RunMetadata, summary: PaperEvalSummary, report_url: str = "",
) -> dict[str, Any]:
    embed = {
        "title": f"台股策略紙上績效週報｜{summary.week_label}",
        "fields": [{"name": "近四週績效", "value": "\n".join(_weekly_eval_lines(run_meta, summary)), "inline": False}],
        "footer": {"text": PAPER_DISCLAIMER},
    }
    if report_url:
        embed["url"] = report_url
    _enforce_embed_limits([embed])
    return {"embeds": [embed], "allowed_mentions": {"parse": []}}


def build_weekly_eval_telegram_message(
    run_meta: RunMetadata, summary: PaperEvalSummary, report_url: str = "",
) -> str:
    lines = [
        f"台股策略紙上績效週報｜{summary.week_label}",
        *_weekly_eval_lines(run_meta, summary),
        PAPER_DISCLAIMER,
    ]
    if report_url:
        lines.append(f"完整週報｜{report_url}")
    return _clip("\n".join(lines), 3900)


def send_weekly_eval_notifications(
    settings: AppSettings, run_meta: RunMetadata, summary: PaperEvalSummary,
    relative_report_path: str, dry_run: bool = False, *, report_commit_sha: str | None = None,
    report_sha256: str | None = None, delivery_dir: Path = CACHE_DIR / "notification-delivery",
    deadline: float | None = None,
) -> NotificationResult:
    if dry_run or run_meta.is_mock:
        return NotificationResult(skip_reason="預覽模式")
    report_url = (
        f"{settings.github_repo_url}/blob/{report_commit_sha or 'main'}/{relative_report_path}"
        if settings.github_repo_url else ""
    )
    channels: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    if settings.discord_webhook_url:
        channels["Discord"] = (
            settings.discord_webhook_url, [build_weekly_eval_discord_payload(run_meta, summary, report_url)],
        )
    if settings.telegram_bot_token and settings.telegram_chat_id:
        channels["Telegram"] = (f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage", [{
            "chat_id": settings.telegram_chat_id,
            "text": build_weekly_eval_telegram_message(run_meta, summary, report_url),
            "disable_web_page_preview": True,
        }])
    if not channels:
        return NotificationResult(skip_reason="未配置 Discord 或 Telegram")
    digest = report_sha256 or sha256(
        (relative_report_path + summary.model_dump_json()).encode("utf-8"),
    ).hexdigest()
    year, week, _ = date.fromisoformat(run_meta.trade_date_tst).isocalendar()
    return _deliver_logged(delivery_dir / f"{year:04d}-W{week:02d}-strategy-eval.sqlite3", digest, channels, deadline)
