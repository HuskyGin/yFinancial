"""Shared market quality labels and dates for all report channels."""

from src.calculators.market_quality import critical_market_quotes
from src.schemas.market import MarketSnapshot

UNASSESSABLE_LABEL = "資料不足／不可評估"
BUDGET_PAUSED = "因資料不足，暫停定額試算。"


def market_data_dates(snapshot: MarketSnapshot) -> str:
    dates: dict[str, set[str]] = {"美股": set(), "台股": set()}
    for market, _, quote in critical_market_quotes(snapshot):
        dates[market].add(quote.as_of_date if quote and quote.as_of_date else "日期缺失")
    return "｜".join(f"{market} {'、'.join(sorted(days))}" for market, days in dates.items())


def market_data_gaps(snapshot: MarketSnapshot) -> list[str]:
    if snapshot.data_gaps:
        return snapshot.data_gaps
    return ["關鍵行情尚未確認"] if snapshot.data_status == "UNASSESSABLE" else []
