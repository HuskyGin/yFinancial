"""Prepare and apply the Actions artifact without copying unlisted paths."""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

HISTORY_PATH = Path("state/tw_chips_history.json")
HISTORY_MAX_DAYS = 20
ALERT_STATE_PATH = Path("state/alerts_seen.json")
SENTINEL_REPORT_PATH = re.compile(
    r"reports/alerts/[0-9]{4}/[0-9]{2}/[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{4}-L[34]-[a-z0-9][a-z0-9-]{0,47}\.md",
)
_TST = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


def _read_objects(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _report_from_bundle(bundle: Path) -> tuple[Path, str]:
    metadata = _read_objects(bundle / "notification.json")
    mode = metadata["run_meta"]["mode"]
    day = date.fromisoformat(metadata["run_meta"]["trade_date_tst"]).isoformat()
    if mode == "sentinel":
        path = metadata["relative_report_path"]
        if not SENTINEL_REPORT_PATH.fullmatch(path):
            raise ValueError("Invalid sentinel report path in artifact")
        alert = metadata["alert"]
        detected = datetime.strptime(alert["detected_at_tst"], "%Y-%m-%d %H:%M")
        expected = f"reports/alerts/{detected:%Y/%m/%Y-%m-%d-%H%M}-{alert['alert_level']}-{alert['event_slug']}.md"
        if path != expected or day != alert["trade_date_tst"]:
            raise ValueError("Sentinel report path does not match alert")
        return Path(path), metadata["report_sha256"]
    if mode not in {"premarket", "postmarket"}:
        raise ValueError("Invalid report mode")
    path = Path("reports") / day[:4] / day[5:7] / f"{day}-{mode}.md"
    if path.as_posix() != metadata["relative_report_path"]:
        raise ValueError("Invalid report path in artifact")
    return path, metadata["report_sha256"]


def _copy_report(source: Path, destination: Path, checksum: str) -> None:
    if sha256(source.read_text(encoding="utf-8").encode("utf-8")).hexdigest() != checksum:
        raise ValueError("Report checksum does not match notification metadata")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def _alert_timestamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.replace(tzinfo=_TST) if stamp.tzinfo is None else stamp.astimezone(_TST)


def merge_alert_state_data(
    base: dict[str, Any], incoming: dict[str, Any], *, retention_days: int, now: datetime,
) -> dict[str, Any]:
    """合并累计状态。此函数也在具写权限的独立归档进程中运行。"""
    now = now.replace(tzinfo=_TST) if now.tzinfo is None else now.astimezone(_TST)
    cutoff = now - timedelta(days=retention_days)
    events: dict[str, Any] = {}
    counts: dict[str, int] = {}
    for state in (base, incoming):
        if state.get("version", 1) != 1:
            raise ValueError("Invalid sentinel state version")
        for key, event in state.get("events", {}).items():
            stamp = _alert_timestamp(event["last_pushed_at_tst"])
            if stamp < cutoff:
                continue
            previous = events.get(key)
            if previous is None:
                events[key] = event.copy()
                continue
            newest = max((previous, event), key=lambda value: (
                _alert_timestamp(value["last_pushed_at_tst"]), value["last_report_path"],
            ))
            events[key] = {
                **newest,
                "first_seen_at_tst": min(
                    previous["first_seen_at_tst"], event["first_seen_at_tst"], key=_alert_timestamp,
                ),
                "push_count": max(previous["push_count"], event["push_count"]),
            }
        for day, count in state.get("daily_push_counts", {}).items():
            if date.fromisoformat(day) >= cutoff.date():
                counts[day] = max(counts.get(day, 0), count)

    known_counts: dict[str, int] = {}
    for event in events.values():
        day = _alert_timestamp(event["last_pushed_at_tst"]).date()
        first_day = _alert_timestamp(event["first_seen_at_tst"]).date()
        key = day.isoformat()
        known_counts[key] = known_counts.get(key, 0) + (event["push_count"] if day == first_day else 1)
    for day, count in known_counts.items():
        counts[day] = max(count, counts.get(day, 0))
    return {"version": 1, "events": events, "daily_push_counts": counts}


def write_alert_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _guard_alert_paths(root: Path, path: Path) -> None:
    if (root / path).resolve() != root.resolve() / path:
        raise ValueError("Sentinel archive paths must not traverse symlinks")


def _prepare_alert_bundle(bundle: Path, path: Path, checksum: str) -> None:
    for root in (Path("."), bundle):
        for relative in (path, ALERT_STATE_PATH):
            _guard_alert_paths(root, relative)
    state = _read_objects(ALERT_STATE_PATH)
    if not any(event["last_report_path"] == path.as_posix() for event in state.get("events", {}).values()):
        raise ValueError("Sentinel state is missing the generated alert")
    _copy_report(path, bundle / path, checksum)
    write_alert_state(bundle / ALERT_STATE_PATH, state)


def _apply_alert_bundle(bundle: Path, path: Path, checksum: str, retention_days: int) -> None:
    for root in (Path("."), bundle):
        for relative in (path, ALERT_STATE_PATH):
            _guard_alert_paths(root, relative)
    incoming = _read_objects(bundle / ALERT_STATE_PATH)
    metadata = _read_objects(bundle / "notification.json")
    alert = metadata["alert"]
    event = incoming.get("events", {}).get(alert["event_fingerprint"])
    if not event or event["last_report_path"] != path.as_posix():
        raise ValueError("Sentinel state is missing the archived alert")
    if path.exists() and sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest() != checksum:
        raise ValueError("An alert with different content already uses the archive path")
    now = datetime.now(_TST)
    try:
        base = merge_alert_state_data({}, _read_objects(ALERT_STATE_PATH), retention_days=retention_days, now=now)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("归档分支的哨兵状态损坏，以扫描状态恢复")
        base = {}
    merged = merge_alert_state_data(base, incoming, retention_days=retention_days, now=now)
    _copy_report(bundle / path, path, checksum)
    write_alert_state(ALERT_STATE_PATH, merged)


def prepare_bundle(bundle: Path) -> Path:
    path, checksum = _report_from_bundle(bundle)
    if SENTINEL_REPORT_PATH.fullmatch(path.as_posix()):
        _prepare_alert_bundle(bundle, path, checksum)
        return path
    _copy_report(path, bundle / path, checksum)
    current = _read_objects(HISTORY_PATH)
    if current:
        baseline = json.loads(subprocess.check_output(
            ["git", "show", f"HEAD:{HISTORY_PATH.as_posix()}"], encoding="utf-8",
        ))
        delta = {
            day: {key: value for key, value in fields.items() if value != baseline.get(day, {}).get(key)}
            for day, fields in current.items()
        }
        delta = {day: fields for day, fields in delta.items() if fields}
        if delta:
            target = bundle / HISTORY_PATH
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(delta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def apply_bundle(bundle: Path, *, retention_days: int = 7) -> Path:
    path, checksum = _report_from_bundle(bundle)
    if SENTINEL_REPORT_PATH.fullmatch(path.as_posix()):
        _apply_alert_bundle(bundle, path, checksum, retention_days)
        return path
    _copy_report(bundle / path, path, checksum)
    delta = _read_objects(bundle / HISTORY_PATH)
    if delta:
        history = _read_objects(HISTORY_PATH)
        for day, fields in delta.items():
            history.setdefault(day, {}).update(fields)
        history = {day: history[day] for day in sorted(history)[-HISTORY_MAX_DAYS:]}
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "apply"))
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--retention-days", type=int, default=7)
    args = parser.parse_args()
    path = (
        prepare_bundle(args.bundle) if args.phase == "prepare"
        else apply_bundle(args.bundle, retention_days=args.retention_days)
    )
    print(path.as_posix())


if __name__ == "__main__":
    main()
