"""从归档报告与状态账本生成研究总览，可在隔离模式下独立执行。"""

import argparse
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

_TST = timezone(timedelta(hours=8))
_DAILY = re.compile(r"(\d{4}-\d{2}-\d{2})-(premarket|postmarket)\.md")
_ALERT = re.compile(r"reports/alerts/\d{4}/\d{2}/\d{4}-\d{2}-\d{2}-\d{4}-L[34]-[a-z0-9][a-z0-9-]{0,47}\.md")
_WEEKLY = re.compile(r"\d{4}-W(?:0[1-9]|[1-4]\d|5[0-3])-strategy-eval\.md")
_MODES = {"premarket": "盤前", "postmarket": "盤後"}
_STRATEGIES = {"conservative": "穩健", "balanced": "均衡", "aggressive": "積極"}


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _read_state(state_dir: Path, filename: str) -> dict:
    try:
        return _mapping(json.loads((state_dir / filename).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _cell(value: object) -> str:
    return str(value if value is not None else "—").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _row(*values: object) -> str:
    return "| " + " | ".join(_cell(value) for value in values) + " |"


def _local(value: datetime) -> datetime:
    return value.astimezone(_TST) if value.tzinfo else value.replace(tzinfo=_TST)


def _daily_metadata(path: Path) -> tuple[str, str, str]:
    with path.open(encoding="utf-8") as stream:
        header = "".join(line for _, line in zip(range(40), stream))
    # 盘后旧版把灯号列在正文开头，未单独输出资料健康状态。
    warning = re.search(r"\*\*資料狀態與動盪評估\*\*[｜：:]\s*(.+)", header)
    health = re.search(r"\*\*資料健康狀態\*\*[｜：:]\s*(.+)", header)
    level = re.search(r"\*\*動盪風險燈號\*\*[｜：:][^\n]*?\b(L[0-4])\b", header)
    audit = re.search(r"\*\*稽核狀態\*\*[｜：:]\s*(.+)", header)
    if warning:
        status = warning[1].strip()
    elif health:
        status = health[1].strip()
    elif "**資料缺口**" in header:
        status = "部分來源降級（已標註）"
    else:
        status = "未標示"
    return status, level[1] if level else "—", audit[1].strip() if audit else "—"


def _daily_section(reports_dir: Path) -> list[str]:
    reports = []
    for path in reports_dir.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"):
        match = _DAILY.fullmatch(path.name)
        if match and path.is_file() and match[1][:7].replace("-", "/") == path.relative_to(reports_dir).as_posix()[:7]:
            reports.append((match[1], match[2], path))
    reports.sort(key=lambda report: (report[0], report[1] == "postmarket"), reverse=True)
    latest = {}
    for report in reports:
        latest.setdefault(report[1], report)

    def row(report: tuple[str, str, Path]) -> str:
        day, mode, path = report
        link = f"[{day}]({path.relative_to(reports_dir).as_posix()})"
        return _row(_MODES[mode], link, *_daily_metadata(path))

    title = "| 時段 | 交易日與報告 | 資料狀態 | 動盪等級 | A6 稽核 |"
    divider = "|---|---|---|---|---|"
    return [
        "## 最新盤前／盤後日報", "", title, divider,
        *(row(latest[mode]) if mode in latest else _row(label, "尚無日報", "—", "—", "—")
          for mode, label in _MODES.items()),
        "", "### 最近 5 份日報速覽", "",
        *([title, divider, *(row(report) for report in reports[:5])] if reports else ["尚無日報歸檔。"]),
    ]


def _alert_section(state_dir: Path, now: datetime) -> list[str]:
    events = []
    for event in _mapping(_read_state(state_dir, "alerts_seen.json").get("events")).values():
        event = _mapping(event)
        if event.get("last_alert_level") not in ("L3", "L4"):
            continue
        try:
            stamp = _local(datetime.fromisoformat(str(event.get("last_pushed_at_tst", ""))))
        except ValueError:
            continue
        if now - timedelta(days=7) <= stamp <= now:
            events.append((stamp, event))
    events.sort(key=lambda item: item[0], reverse=True)
    lines = ["## 近 24 小時／近 7 日市場動盪哨兵警訊", ""]
    if not events:
        return [*lines, "近期無 L3/L4 動盪警訊。"]
    lines.extend([
        "| 最後推播（TST） | 時段 | 等級 | TSI | 證實狀態 | 推播次數 | 事件 |",
        "|---|---|---|---:|---|---:|---|",
    ])
    for stamp, event in events:
        path = str(event.get("last_report_path", ""))
        fingerprint = re.sub(r"[^a-zA-Z0-9:-]", "", str(event.get("event_fingerprint") or "")) or "警訊全文"
        link = f"[{fingerprint}]({path.removeprefix('reports/')})" if _ALERT.fullmatch(path) else fingerprint
        window = "近 24 小時" if now - stamp <= timedelta(hours=24) else "近 7 日"
        lines.append(_row(
            f"{stamp:%Y-%m-%d %H:%M}", window, event["last_alert_level"], event.get("last_tsi_score"),
            event.get("last_verification_status"), event.get("push_count"), link,
        ))
    return lines


def _number(value: object, spec: str, suffix: str = "") -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and -float("inf") < value < float("inf"):
        return f"{value:{spec}}{suffix}"
    return "—"


def _chips_section(state_dir: Path) -> list[str]:
    history = _read_state(state_dir, "tw_chips_history.json")
    latest = None
    for day, snapshot in sorted(history.items(), reverse=True):
        try:
            if date.fromisoformat(day).isoformat() != day:
                continue
        except ValueError:
            continue
        snapshot = _mapping(snapshot)
        institutional = _mapping(snapshot.get("institutional"))
        futures = _mapping(snapshot.get("futures"))
        if institutional or futures:
            latest = day
            break
    lines = ["## 台股最新法人籌碼快照", ""]
    if latest is None:
        return [*lines, "尚無法人籌碼快照。"]
    lines.extend([f"交易日 **{latest}**", "", "| 法人 | 買賣超（億元） | 連買／連賣 |", "|---|---:|---|"])
    for field, label in (("foreign", "外資"), ("trust", "投信"), ("dealer", "自營商"), ("total", "三大法人")):
        streak = institutional.get(f"{field}_streak_days")
        if isinstance(streak, int) and streak:
            streak_label = f"連{'買' if streak > 0 else '賣'} {abs(streak)} 天"
        else:
            streak_label = "—"
        lines.append(_row(label, _number(institutional.get(f"{field}_net_bn"), "+,.2f"), streak_label))
    oi = _number(futures.get("foreign_tx_net_oi"), "+,.0f", " 口")
    change = _number(futures.get("foreign_tx_oi_change"), "+,.0f", " 口")
    return [*lines, "", f"- 外資台指期淨未平倉 **{oi}**｜較前一交易日增減 **{change}**"]


def _paper_section(reports_dir: Path, state_dir: Path) -> list[str]:
    summary = _read_state(state_dir, "paper_eval_summary.json")
    weekly = max(
        (path for path in (reports_dir / "weekly-eval").glob("*.md") if _WEEKLY.fullmatch(path.name) and path.is_file()),
        default=None,
    )
    lines = ["## 每週紙上績效追蹤 KPI（近 4 週）", ""]
    if weekly:
        lines.extend([f"[最新週報 {weekly.name[:8]}](weekly-eval/{weekly.name})", ""])
    else:
        lines.extend(["尚無每週績效報告歸檔。", ""])
    if summary.get("window_start") and summary.get("as_of_date"):
        lines.extend([f"統計區間 **{summary['window_start']} 至 {summary['as_of_date']}**", ""])
    metrics = (
        "win_rate_1d_pct", "win_rate_5d_pct", "avg_return_1d_pct",
        "avg_return_5d_pct", "stop_loss_rate_pct", "avg_max_drawdown_pct",
    )
    lines.extend([
        "| 風格 | 樣本數 | 1 日勝率 | 5 日勝率 | 1 日平均報酬（含稅費） | 5 日平均報酬（含稅費） | 停損率 | 平均最大回撤 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    strategies = _mapping(summary.get("by_strategy"))
    for strategy, label in _STRATEGIES.items():
        stats = _mapping(strategies.get(strategy))
        lines.append(_row(label, stats.get("sample_count", 0), *(_number(stats.get(key), ".2f", "%") for key in metrics)))
    hints = summary.get("calibration_suggestions")
    if isinstance(hints, list) and hints:
        lines.extend(["", "### 校準提示", "", *(f"- {_cell(hint)}" for hint in hints if isinstance(hint, str))])
    else:
        lines.extend(["", "目前無校準提示。"])
    return lines


def render_dashboard_markdown(reports_dir: Path, state_dir: Path, *, now: datetime | None = None) -> str:
    return "\n".join([
        "# 研究總覽", "",
        *_daily_section(reports_dir), "",
        *_alert_section(state_dir, _local(now) if now is not None else datetime.now(_TST)), "",
        *_chips_section(state_dir), "",
        *_paper_section(reports_dir, state_dir), "",
    ])


def write_dashboard_markdown(reports_dir: Path, state_dir: Path, *, now: datetime | None = None) -> Path:
    content = render_dashboard_markdown(reports_dir, state_dir, now=now)
    reports_dir.mkdir(parents=True, exist_ok=True)
    target = reports_dir / "DASHBOARD.md"
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=reports_dir, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="生成研究總覽")
    parser.add_argument("--dry-run", action="store_true", help="輸出 Markdown，不寫入檔案")
    args = parser.parse_args()
    paths = (Path("reports"), Path("state"))
    if args.dry_run:
        print(render_dashboard_markdown(*paths), end="")
    else:
        print(write_dashboard_markdown(*paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
