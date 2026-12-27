"""哨兵的事件指纹、冷却与推播状态。"""

import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from src.config_loader import STATE_DIR, TAIPEI_TZ, now_taipei
from src.publishers.archive_bundle import merge_alert_state_data, write_alert_state
from src.schemas.sentinel import AlertSeenEvent, AlertsSeenState, CooldownDecision, SentinelAlertSchema

logger = logging.getLogger(__name__)
ALERTS_SEEN_PATH = STATE_DIR / "alerts_seen.json"
AlertEventRecord = AlertSeenEvent


def normalize_event_slug(raw_slug: str, fallback_category: str = "market-alert") -> str:
    def normalize(value: str) -> str:
        return re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")[:48].rstrip("-")

    return normalize(raw_slug) or normalize(fallback_category) or "market-alert"


def build_event_fingerprint(trade_date_tst: str, raw_slug: str, fallback_category: str = "market-alert") -> str:
    return f"{date.fromisoformat(trade_date_tst).isoformat()}:{normalize_event_slug(raw_slug, fallback_category)}"


def load_alerts_seen(path: Path | None = None) -> AlertsSeenState:
    try:
        return AlertsSeenState.model_validate_json((path or ALERTS_SEEN_PATH).read_bytes())
    except FileNotFoundError:
        return AlertsSeenState()
    except (OSError, ValueError) as exc:
        logger.warning("哨兵状态无法读取，使用空状态（%s）", type(exc).__name__)
        return AlertsSeenState()


def _taipei(value: datetime) -> datetime:
    return value.replace(tzinfo=TAIPEI_TZ) if value.tzinfo is None else value.astimezone(TAIPEI_TZ)


def load_recent_pushed_alerts(
    now: datetime, *, window_hours: int = 24, path: Path | None = None,
) -> list[AlertEventRecord]:
    end = _taipei(now)
    start = end - timedelta(hours=window_hours)
    return sorted(
        (event for event in load_alerts_seen(path).events.values()
         if start <= _taipei(event.last_pushed_at_tst) <= end),
        key=lambda event: _taipei(event.last_pushed_at_tst), reverse=True,
    )


def save_alerts_seen(
    state: AlertsSeenState, path: Path | None = None, *, retention_days: int = 7, now: datetime | None = None,
) -> None:
    pruned = merge_alerts_seen(AlertsSeenState(), state, retention_days=retention_days, now=now)
    write_alert_state(path or ALERTS_SEEN_PATH, pruned.model_dump(mode="json"))


def merge_alerts_seen(
    base: AlertsSeenState, incoming: AlertsSeenState, *, retention_days: int = 7, now: datetime | None = None,
) -> AlertsSeenState:
    return AlertsSeenState.model_validate(merge_alert_state_data(
        base.model_dump(mode="json"), incoming.model_dump(mode="json"),
        retention_days=retention_days, now=_taipei(now or now_taipei()),
    ))


def evaluate_cooldown_and_cap(
    alert: SentinelAlertSchema, state: AlertsSeenState, now: datetime, thresholds_cfg: dict[str, Any],
    *, force: bool = False,
) -> CooldownDecision:
    settings = thresholds_cfg.get("sentinel", {})
    if alert.alert_level not in ("L3", "L4") or alert.tsi_score < 60:
        return CooldownDecision(action="BELOW_THRESHOLD", should_push=False, reason="TSI 未達推播門檻")
    if force:
        return CooldownDecision(action="PUSH", should_push=True, reason="人工強制執行")

    local_now = _taipei(now)
    today = local_now.date().isoformat()
    if alert.alert_level != "L4" and state.daily_push_counts.get(today, 0) >= settings.get("daily_push_limit", 5):
        return CooldownDecision(action="SUPPRESSED_DAILY_CAP", should_push=False, reason="已達每日推播上限")

    previous = state.events.get(alert.event_fingerprint)
    cooldown = timedelta(hours=settings.get("cooldown_hours", 4))
    if previous and local_now - _taipei(previous.last_pushed_at_tst) < cooldown:
        reasons = []
        if previous.last_alert_level == "L3" and alert.alert_level == "L4":
            reasons.append("燈號升至 L4")
        if alert.tsi_score - previous.last_tsi_score >= settings.get("escalation_score_delta", 15):
            reasons.append("TSI 顯著上升")
        if (
            previous.last_verification_status in {"市場傳聞-未證實", "單一媒體報導"}
            and alert.verification_status in {"官方公告", "多方權威確認"}
        ):
            reasons.append("來源證實程度升級")
        if reasons:
            return CooldownDecision(
                action="ESCALATED_PUSH", should_push=True, is_escalation=True, reason="、".join(reasons),
            )
        return CooldownDecision(action="SUPPRESSED_COOLDOWN", should_push=False, reason="同一事件仍在冷卻期")
    return CooldownDecision(action="PUSH", should_push=True, reason="符合推播條件")


def record_pushed_alert(
    state: AlertsSeenState, alert: SentinelAlertSchema, report_rel_path: str, now: datetime,
) -> AlertsSeenState:
    if alert.alert_level not in ("L3", "L4"):
        raise ValueError("仅记录 L3/L4 推播")
    now = _taipei(now)
    day = now.date().isoformat()
    key = alert.event_fingerprint
    previous = state.events.get(key)
    if previous and previous.last_report_path == report_rel_path:
        return state
    events = {**state.events, key: AlertSeenEvent(
        event_fingerprint=key,
        first_seen_at_tst=previous.first_seen_at_tst if previous else now,
        last_pushed_at_tst=now,
        last_alert_level=alert.alert_level,
        last_tsi_score=alert.tsi_score,
        last_verification_status=alert.verification_status,
        push_count=previous.push_count + 1 if previous else 1,
        last_report_path=report_rel_path,
    )}
    return AlertsSeenState(
        events=events, daily_push_counts={**state.daily_push_counts, day: state.daily_push_counts.get(day, 0) + 1},
    )
