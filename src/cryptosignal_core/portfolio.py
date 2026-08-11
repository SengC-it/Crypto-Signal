from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from heapq import merge
from itertools import groupby
from typing import Iterable, Iterator, Sequence

from .config import AppConfig
from .models import BacktestTrade
from .risk import day_key, resolve_timezone


def trade_sort_key(trade: BacktestTrade) -> tuple[int, str, str]:
    return (trade.entry_time_ms, trade.symbol, trade.direction.value)


def candidate_priority(trade: BacktestTrade) -> tuple[float, float, float, str, str]:
    """Rank simultaneous candidates using only entry-time information.

    The old portfolio layer accepted candidates in symbol-name order. Score is
    the strategy's entry-time quality signal; the cost ratio is a tie-breaker
    using the pre-trade cost estimate carried by the signal.
    """

    price_risk = max(trade.risk_unit - trade.estimated_cost, 1e-9)
    cost_ratio = trade.estimated_cost / price_risk
    return (
        -trade.score,
        cost_ratio,
        trade.risk_unit,
        trade.symbol,
        trade.direction.value,
    )


def merge_trade_streams(
    streams: Sequence[Iterable[BacktestTrade]],
) -> Iterator[BacktestTrade]:
    """Merge per-symbol streams that are already sorted by entry time."""

    return merge(*streams, key=trade_sort_key)


@dataclass
class PortfolioReport:
    candidates: int = 0
    trades: list[BacktestTrade] = field(default_factory=list)
    skipped_by_daily_limit: int = 0
    skipped_by_position_limit: int = 0
    skipped_by_symbol_direction: int = 0
    skipped_by_account_floor: int = 0
    equity_curve: list[tuple[int, float]] = field(default_factory=list)
    daily_realized_pnl: dict[str, float] = field(default_factory=dict)

    @property
    def net_pnl(self) -> float:
        return sum(trade.net_pnl for trade in self.trades)

    @property
    def raw_pnl(self) -> float:
        return sum(trade.raw_pnl for trade in self.trades)

    @property
    def fees(self) -> float:
        return sum(trade.fees for trade in self.trades)

    @property
    def funding_pnl(self) -> float:
        return sum(trade.funding_pnl for trade in self.trades)

    @property
    def slippage_cost(self) -> float:
        return sum(trade.slippage_cost for trade in self.trades)

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        return sum(trade.net_pnl > 0 for trade in self.trades) / len(self.trades)

    @property
    def profit_factor(self) -> float:
        gross_profit = sum(max(trade.net_pnl, 0.0) for trade in self.trades)
        gross_loss = abs(sum(min(trade.net_pnl, 0.0) for trade in self.trades))
        if gross_loss == 0:
            return float("inf") if gross_profit else 0.0
        return gross_profit / gross_loss

    @property
    def max_drawdown(self) -> float:
        peak: float | None = None
        maximum = 0.0
        for _, equity in self.equity_curve:
            peak = equity if peak is None else max(peak, equity)
            if peak and equity < peak:
                maximum = max(maximum, (peak - equity) / peak)
        return maximum

    def weekly_trade_counts(self, timezone_name: str = "Asia/Shanghai") -> dict[str, int]:
        zone = resolve_timezone(timezone_name)
        counts: dict[str, int] = {}
        for trade in self.trades:
            moment = datetime.fromtimestamp(trade.entry_time_ms / 1000.0, tz=timezone.utc)
            local = moment.astimezone(zone)
            year, week, _ = local.isocalendar()
            key = f"{year}-W{week:02d}"
            counts[key] = counts.get(key, 0) + 1
        return counts


class PortfolioBacktestEngine:
    """Apply account-wide limits to per-symbol trade candidates.

    Candidates sharing an entry timestamp are ranked by entry-time score before
    the position and loss gates are applied. The daily/account gates continue to
    reserve active planned risk; this remains conservative until a full
    portfolio mark-to-market event stream is available.
    """

    def __init__(self, config: AppConfig):
        self.config = config

    def run(self, candidates: Iterable[BacktestTrade]) -> PortfolioReport:
        report = PortfolioReport()
        active: list[BacktestTrade] = []
        realized_total = 0.0

        ordered = sorted(candidates, key=trade_sort_key)
        batches = groupby(ordered, key=lambda trade: trade.entry_time_ms)
        for entry_time_ms, batch_iter in batches:
            batch = sorted(batch_iter, key=candidate_priority)
            still_active: list[BacktestTrade] = []
            for trade in active:
                if trade.exit_time_ms <= entry_time_ms:
                    realized_total += trade.net_pnl
                    exit_day = day_key(
                        trade.exit_time_ms,
                        self.config.risk.reset_timezone,
                    )
                    report.daily_realized_pnl[exit_day] = (
                        report.daily_realized_pnl.get(exit_day, 0.0) + trade.net_pnl
                    )
                else:
                    still_active.append(trade)
            active = still_active

            for candidate in batch:
                report.candidates += 1

                if any(
                    trade.symbol == candidate.symbol
                    and trade.direction is candidate.direction
                    for trade in active
                ):
                    report.skipped_by_symbol_direction += 1
                    continue

                if len(active) >= self.config.risk.max_positions:
                    report.skipped_by_position_limit += 1
                    continue

                entry_day = day_key(
                    candidate.entry_time_ms,
                    self.config.risk.reset_timezone,
                )
                realized_today = report.daily_realized_pnl.get(entry_day, 0.0)
                open_risk = sum(max(trade.risk_unit, 0.0) for trade in active)
                candidate_risk = max(candidate.risk_unit, 0.0)
                projected_daily_loss = max(0.0, -realized_today) + open_risk + candidate_risk
                if projected_daily_loss > self.config.risk.daily_loss_limit:
                    report.skipped_by_daily_limit += 1
                    continue

                if (
                    self.config.risk.account_equity
                    + realized_total
                    - open_risk
                    - candidate_risk
                    <= 0.0
                ):
                    report.skipped_by_account_floor += 1
                    continue

                active.append(candidate)
                report.trades.append(candidate)
                report.equity_curve.append(
                    (
                        candidate.entry_time_ms,
                        self.config.risk.account_equity
                        + realized_total
                        - sum(max(trade.risk_unit, 0.0) for trade in active),
                    )
                )

        for trade in active:
            realized_total += trade.net_pnl
            exit_day = day_key(trade.exit_time_ms, self.config.risk.reset_timezone)
            report.daily_realized_pnl[exit_day] = (
                report.daily_realized_pnl.get(exit_day, 0.0) + trade.net_pnl
            )

        if report.trades:
            last_exit = max(trade.exit_time_ms for trade in report.trades)
            report.equity_curve.append(
                (last_exit, self.config.risk.account_equity + realized_total)
            )
        return report


def group_trade_metrics(trades: Iterable[BacktestTrade]) -> dict[str, float | int]:
    records = list(trades)
    gross_profit = sum(max(trade.net_pnl, 0.0) for trade in records)
    gross_loss = abs(sum(min(trade.net_pnl, 0.0) for trade in records))
    return {
        "samples": len(records),
        "win_probability": (
            sum(trade.net_pnl > 0 for trade in records) / len(records)
            if records
            else 0.0
        ),
        "expectancy_r": (
            sum(trade.r_multiple for trade in records) / len(records)
            if records
            else 0.0
        ),
        "net_pnl": sum(trade.net_pnl for trade in records),
        "raw_pnl": sum(trade.raw_pnl for trade in records),
        "fees": sum(trade.fees for trade in records),
        "funding_pnl": sum(trade.funding_pnl for trade in records),
        "slippage_cost": sum(trade.slippage_cost for trade in records),
        "profit_factor": (
            gross_profit / gross_loss if gross_loss else (float("inf") if gross_profit else 0.0)
        ),
    }


def trade_breakdown(trades: Iterable[BacktestTrade]) -> dict[str, object]:
    records = list(trades)
    by_direction: dict[str, list[BacktestTrade]] = {"LONG": [], "SHORT": []}
    outcomes: dict[str, int] = {}
    for trade in records:
        by_direction[trade.direction.value].append(trade)
        outcomes[trade.outcome] = outcomes.get(trade.outcome, 0) + 1
    return {
        "outcomes": dict(sorted(outcomes.items())),
        "directions": {
            direction: group_trade_metrics(direction_trades)
            for direction, direction_trades in by_direction.items()
            if direction_trades
        },
        "average_bars_held": (
            sum(trade.bars_held for trade in records) / len(records)
            if records
            else 0.0
        ),
        "average_mfe_r": (
            sum(trade.mfe_r for trade in records) / len(records) if records else 0.0
        ),
        "average_mae_r": (
            sum(trade.mae_r for trade in records) / len(records) if records else 0.0
        ),
    }
