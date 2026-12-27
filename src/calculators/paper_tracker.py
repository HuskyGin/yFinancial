"""每日策略登记与确定性纸上回测。"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import mean
from typing import Any

from src.config_loader import PROJECT_ROOT
from src.publishers.archive_bundle import (
    PAPER_LEDGER_PATH,
    PAPER_SUMMARY_PATH,
    merge_paper_ledger_data,
    paper_state_lock,
    paper_week_label,
    write_state_json,
)
from src.schemas.paper_eval import (
    STRATEGY_LABELS,
    TSI_BANDS,
    PaperAllocation,
    PaperEvalStats,
    PaperEvalSummary,
    PaperEvaluation,
    PaperLedger,
    PaperLedgerEntry,
)
from src.schemas.strategy import BudgetStrategyOutput

logger = logging.getLogger(__name__)
FEE = 0.001425
SELL_TAX = {"stock": 0.003, "etf": 0.001}
OHLC = dict[str, list[dict[str, Any]]]
HistoryFetcher = Callable[[list[str], str, str], OHLC]


def load_paper_ledger(path: Path = PROJECT_ROOT / PAPER_LEDGER_PATH) -> PaperLedger:
    try:
        ledger = PaperLedger.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return PaperLedger()
    if any(key != entry.entry_id for key, entry in ledger.entries.items()):
        raise ValueError("纸上账本主键与策略不符")
    return ledger


def load_paper_eval_summary(path: Path = PROJECT_ROOT / PAPER_SUMMARY_PATH) -> PaperEvalSummary:
    try:
        return PaperEvalSummary.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return PaperEvalSummary()
    except (OSError, ValueError):
        logger.warning("纸上绩效摘要无法读取，使用空摘要")
        return PaperEvalSummary()


def _merge_and_save(
    path: Path, ledger: PaperLedger, as_of: date, *, evaluations_only: bool = False,
) -> PaperLedger:
    merged = PaperLedger.model_validate(merge_paper_ledger_data(
        load_paper_ledger(path).model_dump(mode="json"),
        ledger.model_dump(mode="json"),
        as_of=as_of,
        evaluations_only=evaluations_only,
    ))
    write_state_json(path, merged.model_dump(mode="json"))
    return merged


def record_paper_strategies(
    strategy: BudgetStrategyOutput, alert_level: str, *,
    path: Path = PROJECT_ROOT / PAPER_LEDGER_PATH, now: datetime | None = None,
) -> PaperLedger | None:
    if not strategy.compliance_checked or alert_level not in ("L0", "L1", "L2", "L3", "L4"):
        return None
    band = "L0-L1" if alert_level in ("L0", "L1") else "L2" if alert_level == "L2" else "L3-L4"
    day = date.fromisoformat(strategy.trade_date_tst)
    recorded_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="microseconds")
    incoming = PaperLedger()
    for plan in strategy.plans:
        prices = {position.ticker: position.unit_price_twd for tier in plan.tiers for position in tier.positions}
        allocations = plan.blueprint.allocations
        if any(not prices.get(a.ticker) for a in allocations):
            logger.warning("策略 %s 缺少参考价格，跳过登记", plan.blueprint.strategy_id)
            continue
        entry = PaperLedgerEntry(
            trade_date_tst=day,
            mode=strategy.mode,
            strategy_id=plan.blueprint.strategy_id,
            tsi_band=band,
            recorded_at=recorded_at,
            allocations=[
                PaperAllocation(
                    ticker=a.ticker, asset_type=a.asset_type, target_weight_pct=a.target_weight_pct,
                    entry_ref_price=prices[a.ticker], stop_loss_pct=a.stop_loss_pct, entry_note=a.entry_note,
                ) for a in allocations
            ],
            tier_weights_pct={
                tier.tier_key: {p.ticker: p.actual_weight_pct for p in tier.positions} for tier in plan.tiers
            },
        )
        incoming.entries[entry.entry_id] = entry
    if not incoming.entries:
        return None
    with paper_state_lock(path):
        return _merge_and_save(path, incoming, day)


def save_paper_week(
    ledger: PaperLedger, summary: PaperEvalSummary, *,
    ledger_path: Path = PROJECT_ROOT / PAPER_LEDGER_PATH,
    summary_path: Path = PROJECT_ROOT / PAPER_SUMMARY_PATH,
    for_archive: bool = False,
) -> None:
    if summary.as_of_date is None:
        raise ValueError("周报摘要缺少评估日期")
    with paper_state_lock(ledger_path):
        _merge_and_save(ledger_path, ledger, summary.as_of_date, evaluations_only=True)
        latest = load_paper_eval_summary(summary_path).as_of_date
        if for_archive or latest is None or summary.as_of_date >= latest:
            write_state_json(summary_path, summary.model_dump(mode="json"))


def _net_return(allocation: PaperAllocation, price: float) -> float:
    return (
        price * (1 - FEE - SELL_TAX[allocation.asset_type])
        / (allocation.entry_ref_price * (1 + FEE)) - 1
    ) * 100


def _bars(history: OHLC) -> dict[str, dict[date, tuple[float, float, float]]]:
    validated: dict[str, dict[date, tuple[float, float, float]]] = {}
    for ticker, rows in history.items():
        validated[ticker] = bars = {}
        for row in rows:
            try:
                day = date.fromisoformat(row["date"])
                opening, high, low, close = (float(row[key]) for key in ("open", "high", "low", "close"))
                if all(math.isfinite(value) and value > 0 for value in (opening, high, low, close)):
                    if low <= min(opening, close) and max(opening, close) <= high:
                        bars[day] = (opening, low, close)
            except (TypeError, ValueError, KeyError):
                continue
    return validated


def _evaluate_entry(
    entry: PaperLedgerEntry, bars: dict[str, dict[date, tuple[float, float, float]]],
    sessions: list[date], as_of: date,
) -> PaperEvaluation | None:
    days = [day for day in sessions if entry.trade_date_tst < day][:5]
    stops = {
        a.ticker: float(Decimal(str(a.entry_ref_price)) * (1 - Decimal(str(a.stop_loss_pct)) / 100))
        for a in entry.allocations
    }
    exits: dict[str, float] = {}
    returns: list[float] = []
    drawdown = 0.0
    gaps: list[str] = []
    for day in days:
        missing = [a.ticker for a in entry.allocations if a.ticker not in exits and day not in bars.get(a.ticker, {})]
        if missing:
            gaps.extend(f"{day} {ticker} 缺少 OHLC" for ticker in missing)
            break
        daily_return = intraday_return = 0.0
        for allocation in entry.allocations:
            ticker = allocation.ticker
            if ticker in exits:
                low = close = exits[ticker]
            else:
                opening, low, close = bars[ticker][day]
                if low <= stops[ticker]:
                    low = close = exits[ticker] = min(opening, stops[ticker])
            daily_return += _net_return(allocation, close) * allocation.target_weight_pct / 100
            intraday_return += _net_return(allocation, low) * allocation.target_weight_pct / 100
        returns.append(daily_return)
        drawdown = min(drawdown, intraday_return)

    if not returns:
        if (as_of - entry.trade_date_tst).days <= 10:
            return None
        return PaperEvaluation(
            status="INSUFFICIENT_DATA", as_of_date=as_of, evaluated_days=0,
            data_gaps=gaps or [f"{a.ticker} 缺少後續交易日 OHLC" for a in entry.allocations],
        )
    completed = len(returns) == 5
    return PaperEvaluation(
        status="COMPLETED_5D" if completed else "PARTIAL_1D",
        as_of_date=as_of,
        evaluated_days=len(returns),
        return_1d_pct=returns[0],
        return_5d_pct=returns[-1] if completed else None,
        max_drawdown_5d_pct=drawdown if completed else None,
        stop_loss_triggered=bool(exits),
        stopped_tickers=sorted(exits),
        data_gaps=gaps,
    )


def evaluate_paper_ledger(
    ledger: PaperLedger, as_of_date: date, fetch_history: HistoryFetcher, *,
    is_trading_session: Callable[[date], bool | None] | None = None,
) -> PaperLedger:
    empty = PaperLedger()
    result = PaperLedger.model_validate(merge_paper_ledger_data(
        ledger.model_dump(mode="json"), empty.model_dump(mode="json"), as_of=as_of_date,
    ))
    pending = [
        entry for entry in result.entries.values()
        if entry.trade_date_tst < as_of_date and (
            entry.evaluation is None or (
                entry.evaluation.status != "COMPLETED_5D" and entry.evaluation.as_of_date <= as_of_date
            )
        )
    ]
    if not pending:
        return result
    tickers = sorted({a.ticker for entry in pending for a in entry.allocations})
    start = min(entry.trade_date_tst for entry in pending) + timedelta(days=1)
    bars = _bars(fetch_history(tickers, start.isoformat(), as_of_date.isoformat()))
    sessions = {day for ticker in tickers for day in bars.get(ticker, {}) if start <= day <= as_of_date}
    if is_trading_session is not None:
        # 已知交易日的全市场数据缺口不能被跳过。
        sessions.update(
            day for offset in range((as_of_date - start).days + 1)
            if is_trading_session(day := start + timedelta(days=offset))
        )
    trading_days = sorted(sessions)
    for entry in pending:
        updated = _evaluate_entry(entry, bars, trading_days, as_of_date)
        previous = entry.evaluation
        if updated is not None and (previous is None or updated.evaluated_days >= previous.evaluated_days):
            entry.evaluation = updated
    return result


def _stats(evaluations: Iterable[PaperEvaluation]) -> PaperEvalStats:
    samples = list(evaluations)
    completed = [e for e in samples if e.status == "COMPLETED_5D"]
    one_day = [e.return_1d_pct for e in samples if e.return_1d_pct is not None]
    five_day = [e.return_5d_pct for e in completed if e.return_5d_pct is not None]
    drawdowns = [e.max_drawdown_5d_pct for e in completed if e.max_drawdown_5d_pct is not None]
    wins = [value for value in five_day if value > 0]
    losses = [-value for value in five_day if value < 0]
    return PaperEvalStats(
        sample_count=len(one_day),
        completed_5d_count=len(five_day),
        win_rate_1d_pct=100 * sum(value > 0 for value in one_day) / len(one_day) if one_day else None,
        win_rate_5d_pct=100 * len(wins) / len(five_day) if five_day else None,
        avg_return_1d_pct=mean(one_day) if one_day else None,
        avg_return_5d_pct=mean(five_day) if five_day else None,
        stop_loss_rate_pct=100 * sum(e.stop_loss_triggered for e in completed) / len(completed) if completed else None,
        avg_max_drawdown_pct=mean(drawdowns) if drawdowns else None,
        reward_risk_ratio=mean(wins) / mean(losses) if wins and losses else None,
    )


def build_paper_eval_summary(ledger: PaperLedger, as_of_date: date) -> PaperEvalSummary:
    start = as_of_date - timedelta(days=28)
    window = [
        (entry, entry.evaluation) for entry in ledger.entries.values()
        if start <= entry.trade_date_tst < as_of_date
        and entry.evaluation is not None and entry.evaluation.as_of_date <= as_of_date
    ]
    by_strategy = {
        style: _stats(e for entry, e in window if entry.strategy_id == style)
        for style in STRATEGY_LABELS
    }
    by_tsi_band = {
        band: _stats(e for entry, e in window if entry.tsi_band == band)
        for band in TSI_BANDS
    }
    suggestions = []
    for style, stats in by_strategy.items():
        if stats.completed_5d_count >= 3 and (
            (stats.win_rate_5d_pct is not None and stats.win_rate_5d_pct < 45)
            or (stats.stop_loss_rate_pct is not None and stats.stop_loss_rate_pct >= 50)
        ):
            suggestions.append(f"{STRATEGY_LABELS[style]}策略近期勝率偏低或停損偏多，酌降可行性評分並收緊進場條件。")
    total = _stats(e for _, e in window)
    return PaperEvalSummary(
        as_of_date=as_of_date,
        window_start=start,
        week_label=paper_week_label(as_of_date),
        sample_count=total.sample_count,
        completed_5d_count=total.completed_5d_count,
        by_strategy=by_strategy,
        by_tsi_band=by_tsi_band,
        data_gaps=sorted({f"{entry.entry_id}：{gap}" for entry, evaluation in window for gap in evaluation.data_gaps}),
        calibration_suggestions=suggestions,
    )


def mock_paper_inputs(as_of: date) -> tuple[PaperLedger, HistoryFetcher]:
    sessions = sorted(as_of - timedelta(days=offset) for offset in range(1, 22)
                      if (as_of - timedelta(days=offset)).weekday() < 5)
    ledger = PaperLedger()
    history: OHLC = {}
    for style, band, ticker, day, price in zip(
        STRATEGY_LABELS, TSI_BANDS, ("2330.TW", "0050.TW", "2454.TW"),
        (sessions[-11], sessions[-10], sessions[-2]), (104.0, 90.0, 102.0),
    ):
        entry = PaperLedgerEntry(
            trade_date_tst=day, mode="postmarket", strategy_id=style, tsi_band=band,
            recorded_at=f"{day}T08:00:00+00:00",
            allocations=[PaperAllocation(
                ticker=ticker, asset_type="etf" if ticker == "0050.TW" else "stock",
                entry_ref_price=100, target_weight_pct=80, stop_loss_pct=5,
            )],
        )
        ledger.entries[entry.entry_id] = entry
        history[ticker] = [
            {"date": session.isoformat(), "open": price, "high": price + 1, "low": price - 1, "close": price}
            for session in sessions if session > day
        ]

    def fetch(tickers: list[str], start: str, end: str) -> OHLC:
        return {ticker: [row for row in history[ticker] if start <= row["date"] <= end] for ticker in tickers}

    return ledger, fetch
