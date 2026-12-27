"""检查本机配置、状态账本及公开数据源，不加载 .env。"""

import argparse
import json
import math
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from time import monotonic
from urllib.request import Request, urlopen

import yaml

ROOT = Path(__file__).resolve().parents[1]
_CREDENTIALS = (
    "VERTEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "FRED_API_KEY",
    "DISCORD_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
)
_CONFIGS = ("thresholds.yaml", "watchlist.yaml", "budget_tiers.yaml", "rss_sources.yaml")
_MIS_REQUEST = {
    "MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF",
    "ExpireMonth": "", "RowSize": "1", "PageNo": "", "SortColumn": "", "AscDesc": "A",
}


def _credentials() -> tuple[str, str]:
    present = {name: bool(os.getenv(name, "").strip()) for name in _CREDENTIALS}
    vertex = present["VERTEX_API_KEY"] or os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().upper() == "TRUE"
    ai_key = any(present[name] for name in _CREDENTIALS[:3])
    route = "Vertex AI" if vertex else "AI Studio"
    status = ", ".join(f"{name} {'SET' if is_set else 'MISSING'}" for name, is_set in present.items())
    return ("PASS" if all(present.values()) or (
        ai_key and all(present[name] for name in _CREDENTIALS[3:])
    ) else "WARN", f"AI 路由 {route}；{status}")


def _calendar(years: dict) -> dict[str, set[str]]:
    if not years:
        raise ValueError("休市日历为空")
    calendar = {}
    for year, days in years.items():
        if not re.fullmatch(r"\d{4}", year) or not isinstance(days, list):
            raise ValueError("休市日历格式错误")
        normalized = set()
        for raw in days:
            day = date.fromisoformat(str(raw)).isoformat()
            if str(raw) != day or day[:4] != year or day in normalized:
                raise ValueError("休市日期无效或重复")
            normalized.add(day)
        calendar[year] = normalized
    return calendar


def _config(root: Path) -> tuple[str, str, str | None]:
    configs = {}
    filenames = set(_CONFIGS) | {path.name for path in (root / "config").glob("*.yaml")}
    for name in sorted(filenames):
        try:
            value = yaml.safe_load((root / "config" / name).read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("配置根节点应为对象")
        except (OSError, ValueError, yaml.YAMLError):
            return "FAIL", f"{name} 缺失或格式无效", None
        configs[name] = value
    feeds = configs["rss_sources.yaml"].get("feeds")
    if not isinstance(feeds, list) or not feeds or not isinstance(feeds[0], dict):
        return "FAIL", "RSS 未配置首路来源", None
    rss = feeds[0].get("url")
    if not isinstance(rss, str) or not rss.startswith(("https://", "http://")):
        return "FAIL", "RSS 首路 URL 无效", None
    try:
        worker = (root / "infra/cloudflare-worker/src/taiwan_calendar.js").read_text(encoding="utf-8")
        block = re.search(r"\bexport\s+const\s+TAIWAN_HOLIDAYS\s*=\s*(\{[^}]*\})\s*;", worker)
        if block is None:
            raise ValueError("缺少 Worker 日历")
        js_years = json.loads(re.sub(r",\s*(?=[\]}])", "", block[1]))
        yaml_years = {
            key.removeprefix("taiwan_holidays_"): days
            for key, days in configs["thresholds.yaml"].items()
            if isinstance(key, str) and key.startswith("taiwan_holidays_")
        }
        if _calendar(js_years) != _calendar(yaml_years):
            return "FAIL", "台湾休市日历不一致", rss
    except (OSError, ValueError):
        return "FAIL", "台湾休市日历缺失或格式无效", rss
    return "PASS", f"{len(configs)} 份 YAML 可解析，台湾休市日历一致", rss


def _state(root: Path) -> tuple[str, str]:
    # 复用正式模式的账本结构校验，避免载入运行配置或凭证。
    sys.path.insert(0, str(ROOT))
    from src.schemas.market import TWFuturesSnapshot, TWInstitutionalFlow, TWMarginSnapshot
    from src.schemas.paper_eval import PaperEvalSummary, PaperLedger
    from src.schemas.sentinel import AlertsSeenState

    required = {
        "alerts_seen.json": (AlertsSeenState, ("version", "events", "daily_push_counts")),
        "paper_ledger.json": (PaperLedger, ("version", "entries")),
        "paper_eval_summary.json": (PaperEvalSummary, ("version", "by_strategy", "by_tsi_band", "calibration_suggestions")),
    }
    invalid = []
    for name, (model, keys) in required.items():
        try:
            state = json.loads((root / "state" / name).read_text(encoding="utf-8"))
            if not isinstance(state, dict) or any(key not in state for key in keys):
                raise ValueError("状态缺少必要字段")
            model.model_validate(state)
        except (OSError, ValueError):
            invalid.append(name)
    try:
        history = json.loads((root / "state/tw_chips_history.json").read_text(encoding="utf-8"))
        if not isinstance(history, dict):
            raise ValueError("筹码账本应为对象")
        for day, record in history.items():
            if date.fromisoformat(day).isoformat() != day or not isinstance(record, dict) or not record:
                raise ValueError("筹码交易日无效")
            models = {"institutional": TWInstitutionalFlow, "margin": TWMarginSnapshot, "futures": TWFuturesSnapshot}
            for key, value in record.items():
                if key not in models or models[key].model_validate(value).trade_date != day:
                    raise ValueError("筹码快照日期无效")
    except (OSError, ValueError):
        invalid.append("tw_chips_history.json")
    if not (root / "reports/DASHBOARD.md").is_file():
        invalid.append("reports/DASHBOARD.md")
    return ("FAIL", "缺失或无效 " + "、".join(invalid)) if invalid else ("PASS", "四份账本有效，Dashboard 已归档")


def _connectivity(rss_url: str | None, timeout: float) -> tuple[str, str]:
    sources = [
        ("Yahoo Finance", "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=5d&interval=1d", None),
        ("TWSE", "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK", None),
        ("TPEx", "https://www.tpex.org.tw/openapi/v1/tpex_index", None),
        ("TAIFEX MIS", "https://mis.taifex.com.tw/futures/api/getQuoteList", json.dumps(_MIS_REQUEST).encode()),
        ("RSS 首路", rss_url, None),
    ]

    def probe(source: tuple[str, str | None, bytes | None]) -> tuple[bool, str]:
        label, url, body = source
        if url is None:
            return False, f"{label} 缺少配置"
        headers = {"User-Agent": "Mozilla/5.0 yFinancial/2"}
        if body is not None:
            headers.update({"Content-Type": "application/json", "Origin": "https://mis.taifex.com.tw"})
        started = monotonic()
        try:
            with urlopen(Request(url, data=body, headers=headers), timeout=timeout) as response:
                if not response.read(1):
                    return False, f"{label} 无响应内容"
        except (OSError, ValueError):
            return False, f"{label} 连通失败"
        return True, f"{label} {(monotonic() - started) * 1000:.0f} ms"

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        results = list(pool.map(probe, sources))
    return ("PASS" if all(ok for ok, _ in results) else "WARN", "；".join(result for _, result in results))


def main() -> int:
    parser = argparse.ArgumentParser(description="检查 yFinancial 本机运行环境")
    parser.add_argument("--offline", action="store_true", help="跳过公开数据源连通检查")
    parser.add_argument("--timeout", type=float, default=10.0, help="每个数据源探测超时秒数")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 必须是有限正数")
    config_status, config_detail, rss_url = _config(ROOT)
    checks = [
        ("凭证存在性", *_credentials()),
        ("配置与双端日历", config_status, config_detail),
        ("状态账本与归档", *_state(ROOT)),
        ("数据源连通与延迟", *(("SKIP", "离线模式") if args.offline else _connectivity(rss_url, args.timeout))),
    ]
    print("| 检查项 | 状态 | 结果 |\n|---|---|---|")
    for label, status, detail in checks:
        print(f"| {label} | {status} | {detail} |")
    return int(any(status == "FAIL" for _, status, _ in checks))


if __name__ == "__main__":
    raise SystemExit(main())
