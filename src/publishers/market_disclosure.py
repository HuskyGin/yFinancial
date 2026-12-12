"""Shared market quality labels and dates for all report channels."""

from src.calculators.market_quality import critical_market_quotes
from src.schemas.market import MarketSnapshot

UNASSESSABLE_LABEL = "資料不足／不可評估"
BUDGET_PAUSED = "因資料不足，暫停定額試算。"


def rss_health_detail(snapshot: MarketSnapshot) -> str:
    health = snapshot.rss_health
    if health is None:
        return "未採集"
    detail = f"{health.status}｜成功 {health.succeeded_feeds}/{health.total_feeds} 路"
    if health.failed_feeds:
        detail += f"｜失敗 {len(health.failed_feeds)} 路（{'、'.join(health.failed_feeds)}）"
    if health.last_success_at:
        detail += f"｜最近成功 {health.last_success_at}"
    return detail


def market_data_dates(snapshot: MarketSnapshot) -> str:
    dates: dict[str, set[str]] = {"美股": set(), "台股": set()}
    for market, _, quote in critical_market_quotes(snapshot):
        dates[market].add(quote.as_of_date if quote and quote.as_of_date else "日期缺失")
    return "｜".join(f"{market} {'、'.join(sorted(days))}" for market, days in dates.items())


def market_data_gaps(snapshot: MarketSnapshot) -> list[str]:
    if snapshot.data_gaps:
        return snapshot.data_gaps
    return ["關鍵行情尚未確認"] if snapshot.data_status == "UNASSESSABLE" else []
