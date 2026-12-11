"""Discord Embed and Telegram Bot webhook publishers with retry and length guards."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from src.config_loader import AppSettings, get_http_trust_env
from src.publishers.markdown_renderer import ALERT_EMOJI_MAP
from src.schemas.market import MarketSnapshot, RunMetadata
from src.schemas.reports import DailyReportSchema

logger = logging.getLogger(__name__)

DISCORD_COLOR_MAP = {
    "L0": 0x2ECC71,
    "L1": 0x3498DB,
    "L2": 0xF1C40F,
    "L3": 0xE67E22,
    "L4": 0xE74C3C,
}


def _pct(val: float | None) -> str:
    return f"{val:+.2f}%" if val is not None else "N/A"


def _num(val: float | None, decimals: int = 2) -> str:
    return f"{val:,.{decimals}f}" if val is not None else "N/A"


def build_discord_payload(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema,
    report_url: str = "",
) -> dict[str, Any]:
    """Build a Discord Webhook Embed payload safely within Discord limits."""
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

    fields = [
        {
            "name": "📌 核心摘要",
            "value": f"{report.one_line_us_summary}\n{report.one_line_tw_opening_bias}"[:1000],
            "inline": False,
        },
        {
            "name": "📊 美股連動快照",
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
    if report_url:
        fields.append(
            {
                "name": "🔗 完整報告",
                "value": f"[點此查看 GitHub 完整 Markdown 早報]({report_url})",
                "inline": False,
            }
        )

    title_suffix = " [⚠️ LLM 降級]" if run_meta.is_llm_degraded else ""
    return {
        "embeds": [
            {
                "title": f"{emoji} 台股盤前早報｜{run_meta.trade_date_tst}{title_suffix}（{report.alert_level} {report.regime_label}｜TSI {report.tsi_score}）",
                "color": color,
                "fields": fields,
                "footer": {
                    "text": f"產出於 {run_meta.generated_at_tst} TST｜純研究彙整，非投資建議"
                },
            }
        ]
    }


def build_telegram_message(
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema,
    report_url: str = "",
) -> str:
    """Build a concise Telegram push message safely under Telegram's 4096-char limit."""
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
        f"{emoji}【台股盤前早報｜{run_meta.trade_date_tst}{title_tag}】TSI: {report.tsi_score} ({report.alert_level} {report.regime_label})",
    ]
    if run_meta.is_llm_degraded:
        lines.append(
            f"⚠️ 降級說明：{run_meta.llm_degraded_reason or 'Gemini ADK 暫時不可用，改以真實快照＋規則引擎產出'}"
        )
    lines.extend([
        "",
        "📌 一句話定調",
        report.one_line_us_summary,
        report.one_line_tw_opening_bias,
        "",
        "📊 關鍵連動快照",
        f"• 費半 SOX：{_pct(sox.change_pct if sox else None)}｜NVDA：{_pct(nvda.change_pct if nvda else None)}",
        f"• TSM ADR：{_pct(tsm.change_pct if tsm else None)}（溢折價 {_pct(snapshot.tsm_adr.premium_pct)}）",
        f"• US10Y：{_num(us10y.close if us10y else None)}%｜VIX：{_num(vix.close if vix else None)}｜USD/TWD：{_num(fx.close if fx else None, 3)}",
        "",
        "⚠️ 今日最大變數",
        report.key_conflict_or_watchpoint,
        "",
        f"🧭 基準劇本：{base_sc.expected_behavior}",
    ])
    if report_url:
        lines.extend(["", f"🔗 完整報告：{report_url}"])
    lines.append("\n⚠️ 純財經資訊彙整與研究參考，非投資建議。")

    text = "\n".join(lines)
    return text[:3900]


def _post_with_retry(url: str, payload: dict[str, Any], retries: int = 3) -> None:
    delay = 1.0
    last_exc: Exception | None = None
    with httpx.Client(timeout=10.0, trust_env=get_http_trust_env()) as client:
        for attempt in range(1, retries + 1):
            try:
                resp = client.post(url, json=payload)
                resp.raise_for_status()
                return
            except httpx.HTTPStatusError as exc:
                last_exc = RuntimeError(f"HTTP {exc.response.status_code}")
                logger.warning(
                    "Webhook attempt %d/%d failed: HTTP %s",
                    attempt,
                    retries,
                    exc.response.status_code,
                )
                if attempt < retries:
                    time.sleep(delay)
                    delay *= 2
            except Exception as exc:
                last_exc = RuntimeError(type(exc).__name__)
                logger.warning(
                    "Webhook attempt %d/%d failed: %s",
                    attempt,
                    retries,
                    type(exc).__name__,
                )
                if attempt < retries:
                    time.sleep(delay)
                    delay *= 2
    if last_exc:
        raise last_exc


def send_notifications(
    settings: AppSettings,
    run_meta: RunMetadata,
    snapshot: MarketSnapshot,
    report: DailyReportSchema,
    relative_report_path: str,
    dry_run: bool = False,
) -> tuple[bool, bool, list[str]]:
    """Push report summaries to configured Discord and/or Telegram endpoints."""
    report_url = (
        f"{settings.github_repo_url}/blob/main/{relative_report_path}"
        if settings.github_repo_url
        else ""
    )
    discord_sent = False
    telegram_sent = False
    errors: list[str] = []

    discord_payload = build_discord_payload(run_meta, snapshot, report, report_url)
    telegram_text = build_telegram_message(run_meta, snapshot, report, report_url)

    if dry_run:
        logger.info("[DRY-RUN] Skipping live Discord/Telegram webhook delivery.")
        logger.info("[DRY-RUN] Telegram preview:\n%s", telegram_text)
        return False, False, errors

    if settings.discord_webhook_url:
        try:
            _post_with_retry(settings.discord_webhook_url, discord_payload)
            discord_sent = True
            logger.info("Discord webhook delivered successfully.")
        except Exception as exc:
            errors.append(f"Discord 推播失敗: {exc}")

    if settings.telegram_bot_token and settings.telegram_chat_id:
        tg_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
        tg_payload = {
            "chat_id": settings.telegram_chat_id,
            "text": telegram_text,
            "disable_web_page_preview": True,
        }
        try:
            _post_with_retry(tg_url, tg_payload)
            telegram_sent = True
            logger.info("Telegram notification delivered successfully.")
        except Exception as exc:
            errors.append(f"Telegram 推播失敗: {exc}")

    return discord_sent, telegram_sent, errors
