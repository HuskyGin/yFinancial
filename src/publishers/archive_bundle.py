"""Prepare and apply the Actions artifact without copying unlisted paths."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from typing import Any

HISTORY_PATH = Path("state/tw_chips_history.json")
HISTORY_MAX_DAYS = 20
ALERT_STATE_PATH = Path("state/alerts_seen.json")
PAPER_LEDGER_PATH = Path("state/paper_ledger.json")
PAPER_SUMMARY_PATH = Path("state/paper_eval_summary.json")
LLM_DEGRADED_MARKER = "<!-- yfinancial:llm_degraded -->"
UNASSESSABLE_MARKER = "<!-- yfinancial:unassessable -->"
# 与 market_disclosure.UNASSESSABLE_LABEL 保持一致，供 python3 -I 独立归档进程识别旧档。
UNASSESSABLE_HEADER = "> **資料狀態與動盪評估**｜資料不足／不可評估"
WEEKLY_REPORT_PATH = re.compile(
    r"reports/weekly-eval/[0-9]{4}-W(?:0[1-9]|[1-4][0-9]|5[0-3])-strategy-eval\.md",
)
SENTINEL_REPORT_PATH = re.compile(
    r"reports/alerts/[0-9]{4}/[0-9]{2}/[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{4}-L[34]-[a-z0-9][a-z0-9-]{0,47}\.md",
)
_TST = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


def _read_objects(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def is_degraded_report_text(text: str) -> bool:
    """判断日报正文是否为 LLM 降级模式产物。"""
    return LLM_DEGRADED_MARKER in text[:512]


def is_unassessable_report_text(text: str) -> bool:
    """判断日报正文是否为不可评估报告（兼容未带 HTML 注释标记的旧档）。"""
    head = text[:512]
    return UNASSESSABLE_MARKER in head or UNASSESSABLE_HEADER in head


def _report_from_bundle(bundle: Path) -> tuple[Path, str]:
    _guard_path(bundle, Path("notification.json"))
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
    if mode == "weekly_eval":
        summary = metadata["weekly_eval"]
        week = paper_week_label(date.fromisoformat(day))
        path = paper_report_relative_path(week)
        if (
            path.as_posix() != metadata["relative_report_path"]
            or summary["as_of_date"] != day or summary["week_label"] != week
            or summary.get("version") != 1
        ):
            raise ValueError("周报路径或日期与摘要不符")
        return path, metadata["report_sha256"]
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


def write_state_json(path: Path, state: dict[str, Any]) -> None:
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


write_alert_state = write_state_json


def _guard_path(root: Path, path: Path) -> None:
    if (root / path).resolve() != root.resolve() / path:
        raise ValueError("归档路径不得经过符号链接")


def paper_week_label(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year:04d}-W{week:02d}"


def paper_report_relative_path(week_label: str) -> Path:
    relative = f"reports/weekly-eval/{week_label}-strategy-eval.md"
    if not WEEKLY_REPORT_PATH.fullmatch(relative):
        raise ValueError("无效的周报路径")
    return Path(relative)


def guarded_paper_report_path(reports_dir: Path, week_label: str) -> Path:
    relative = paper_report_relative_path(week_label)
    destination = Path(reports_dir.name, *relative.parts[1:])
    _guard_path(reports_dir.parent, destination)
    return reports_dir.parent / destination


@contextmanager
def paper_state_lock(path: Path):
    """锁定读、合并、写入全过程，原子替换账本时锁仍然有效。"""
    location = str(path.resolve())
    key = sha256(os.path.normcase(location).encode("utf-8")).hexdigest()
    with (Path(gettempdir()) / f"yfinancial-paper-{key}.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _ledger_entries(data: dict[str, Any]) -> dict[str, Any]:
    entries = data.get("entries", {})
    if data.get("version", 1) != 1 or not isinstance(entries, dict):
        raise ValueError("不支持的纸上账本结构")
    for key, entry in entries.items():
        day = date.fromisoformat(entry["trade_date_tst"]).isoformat()
        mode, style = entry["mode"], entry["strategy_id"]
        if (
            key != f"{day}:{mode}:{style}" or mode not in ("premarket", "postmarket")
            or style not in ("conservative", "balanced", "aggressive")
        ):
            raise ValueError("无效的纸上账本主键")
    return entries


def _allocation_signature(entry: dict[str, Any]) -> list[tuple]:
    return sorted((
        a["ticker"], a["asset_type"], a["entry_ref_price"], a["target_weight_pct"], a["stop_loss_pct"],
    ) for a in entry["allocations"])


def _evaluation_order(evaluation: dict[str, Any] | None) -> tuple:
    if evaluation is None:
        return (0, 0, "")
    rank = {"INSUFFICIENT_DATA": 1, "PARTIAL_1D": 2, "COMPLETED_5D": 3}[evaluation["status"]]
    return (rank, evaluation["evaluated_days"], evaluation["as_of_date"])


def merge_paper_ledger_data(
    base: dict[str, Any], incoming: dict[str, Any], *, as_of: date, evaluations_only: bool = False,
) -> dict[str, Any]:
    entries = dict(_ledger_entries(base))
    for key, candidate in _ledger_entries(incoming).items():
        previous = entries.get(key)
        if previous is None:
            if not evaluations_only:
                entries[key] = candidate
            continue
        same_inputs = _allocation_signature(previous) == _allocation_signature(candidate)
        if evaluations_only:
            if same_inputs and _evaluation_order(candidate.get("evaluation")) > _evaluation_order(previous.get("evaluation")):
                entries[key] = {**previous, "evaluation": candidate["evaluation"]}
            continue
        newest = max((candidate, previous), key=lambda entry: _alert_timestamp(entry["recorded_at"]))
        if same_inputs:
            best = max((previous.get("evaluation"), candidate.get("evaluation")), key=_evaluation_order)
            newest = {**newest, "evaluation": best}
        entries[key] = newest
    anchor = max((date.fromisoformat(entry["trade_date_tst"]) for entry in entries.values()), default=as_of)
    cutoff = (max(anchor, as_of) - timedelta(days=90)).isoformat()
    return {"version": 1, "entries": {
        key: entry for key, entry in sorted(entries.items()) if entry["trade_date_tst"] >= cutoff
    }}


def _prepare_paper_bundle(bundle: Path, metadata: dict[str, Any], *, weekly: bool) -> None:
    for root in (Path("."), bundle):
        _guard_path(root, PAPER_LEDGER_PATH)
        if weekly:
            _guard_path(root, PAPER_SUMMARY_PATH)
    try:
        current = _ledger_entries(_read_objects(PAPER_LEDGER_PATH))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        if weekly:
            raise
        logger.warning("纸上账本无法打包，继续归档日报（%s）", type(exc).__name__)
        return
    day = metadata["run_meta"]["trade_date_tst"]
    if weekly:
        summary = _read_objects(PAPER_SUMMARY_PATH)
        if summary != metadata["weekly_eval"]:
            raise ValueError("周报归档摘要与通知元数据不符")
        write_state_json(bundle / PAPER_SUMMARY_PATH, summary)
        # 只携带本次评估结果，归档时核对策略输入，保护较新的日报改稿。
        delta = {
            key: entry for key, entry in current.items()
            if (entry.get("evaluation") or {}).get("as_of_date") == day
        }
    else:
        mode = metadata["run_meta"]["mode"]
        delta = {
            key: {**entry, "evaluation": None} for key, entry in current.items()
            if entry["trade_date_tst"] == day and entry["mode"] == mode
        }
    if delta:
        write_state_json(bundle / PAPER_LEDGER_PATH, {"version": 1, "entries": delta})


def _apply_paper_bundle(bundle: Path, metadata: dict[str, Any], *, weekly: bool) -> None:
    for root in (Path("."), bundle):
        _guard_path(root, PAPER_LEDGER_PATH)
        if weekly:
            _guard_path(root, PAPER_SUMMARY_PATH)
    incoming = _read_objects(bundle / PAPER_LEDGER_PATH)
    day = date.fromisoformat(metadata["run_meta"]["trade_date_tst"])
    for entry in _ledger_entries(incoming).values():
        if weekly:
            if entry["trade_date_tst"] >= day.isoformat() or entry["evaluation"]["as_of_date"] != day.isoformat():
                raise ValueError("周报账本增量日期不符")
        elif (
            entry["trade_date_tst"] != day.isoformat() or entry["mode"] != metadata["run_meta"]["mode"]
            or entry.get("evaluation") is not None
        ):
            raise ValueError("日报账本增量与通知元数据不符")
    summary = _read_objects(bundle / PAPER_SUMMARY_PATH) if weekly else None
    if weekly and summary != metadata["weekly_eval"]:
        raise ValueError("周报归档摘要与通知元数据不符")
    if not (incoming or weekly):
        return
    with paper_state_lock(PAPER_LEDGER_PATH):
        base = _read_objects(PAPER_LEDGER_PATH)
        merged = merge_paper_ledger_data(base, incoming, as_of=day, evaluations_only=weekly)
        if base != merged:
            write_state_json(PAPER_LEDGER_PATH, merged)
        if summary is not None:
            try:
                latest = _read_objects(PAPER_SUMMARY_PATH).get("as_of_date")
                if latest:
                    date.fromisoformat(latest)
            except (ValueError, TypeError, AttributeError):
                latest = None
            if not latest or summary["as_of_date"] >= latest:
                write_state_json(PAPER_SUMMARY_PATH, summary)


def _prepare_alert_bundle(bundle: Path, path: Path, checksum: str) -> None:
    for root in (Path("."), bundle):
        for relative in (path, ALERT_STATE_PATH):
            _guard_path(root, relative)
    state = _read_objects(ALERT_STATE_PATH)
    if not any(event["last_report_path"] == path.as_posix() for event in state.get("events", {}).values()):
        raise ValueError("Sentinel state is missing the generated alert")
    _copy_report(path, bundle / path, checksum)
    write_alert_state(bundle / ALERT_STATE_PATH, state)


def _apply_alert_bundle(bundle: Path, path: Path, checksum: str, retention_days: int) -> None:
    for root in (Path("."), bundle):
        for relative in (path, ALERT_STATE_PATH):
            _guard_path(root, relative)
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
    for root in (Path("."), bundle):
        _guard_path(root, path)
    metadata = _read_objects(bundle / "notification.json")
    weekly = WEEKLY_REPORT_PATH.fullmatch(path.as_posix()) is not None
    _prepare_paper_bundle(bundle, metadata, weekly=weekly)
    _copy_report(path, bundle / path, checksum)
    if weekly:
        return path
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


def apply_bundle(
    bundle: Path, *, retention_days: int = 7, skip_existing_final: bool = False,
) -> Path | None:
    path, checksum = _report_from_bundle(bundle)
    if SENTINEL_REPORT_PATH.fullmatch(path.as_posix()):
        _apply_alert_bundle(bundle, path, checksum, retention_days)
        return path
    for root in (Path("."), bundle):
        _guard_path(root, path)
    if sha256((bundle / path).read_text(encoding="utf-8").encode("utf-8")).hexdigest() != checksum:
        raise ValueError("归档报告校验值不符")
    metadata = _read_objects(bundle / "notification.json")
    weekly = WEEKLY_REPORT_PATH.fullmatch(path.as_posix()) is not None
    if skip_existing_final and not weekly and path.exists():
        existing_text = path.read_text(encoding="utf-8")
        if not (is_degraded_report_text(existing_text) or is_unassessable_report_text(existing_text)):
            logger.info("目标路径 %s 已存在正式日报，跳过重复覆盖归档。", path.as_posix())
            return None
    _apply_paper_bundle(bundle, metadata, weekly=weekly)
    _copy_report(bundle / path, path, checksum)
    if weekly:
        return path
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
    parser.add_argument("--skip-existing-final", action="store_true")
    args = parser.parse_args()
    path = (
        prepare_bundle(args.bundle) if args.phase == "prepare"
        else apply_bundle(
            args.bundle,
            retention_days=args.retention_days,
            skip_existing_final=args.skip_existing_final,
        )
    )
    if path is not None:
        print(path.as_posix())


if __name__ == "__main__":
    main()
