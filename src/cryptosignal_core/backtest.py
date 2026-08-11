from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, Sequence

from .config import AppConfig
from .funding import FundingSeries
from .models import BacktestTrade, Candle, Direction, SignalCandidate
from .risk import (
    adverse_entry_price,
    adverse_exit_price,
    day_key,
    directional_pnl,
    risk_check,
    resolve_timezone,
)


@dataclass
class _OpenPosition:
    signal: SignalCandidate
    entry_index: int
    entry_time_ms: int
    entry_price: float
    stop_price: float
    take_profit_price: float
    quantity: float
    entry_fee: float
    entry_slippage_cost: float
    mfe_price: float
    mae_price: float
    break_even_armed: bool
    initial_quantity: float
    partial_closed: bool
    trailing_armed: bool
    trailing_extreme_price: float
    realized_raw_pnl: float
    realized_exit_fee: float
    realized_funding_pnl: float
    realized_slippage_cost: float


@dataclass
class BacktestReport:
    trades: list[BacktestTrade] = field(default_factory=list)
    skipped_by_daily_limit: int = 0
    skipped_by_position_limit: int = 0
    skipped_by_entry_risk: int = 0
    skipped_by_entry_deviation: int = 0
    equity_curve: list[tuple[int, float]] = field(default_factory=list)

    @property
    def net_pnl(self) -> float:
        return sum(trade.net_pnl for trade in self.trades)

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
        peak = None
        maximum = 0.0
        for _, equity in self.equity_curve:
            peak = equity if peak is None else max(peak, equity)
            if peak:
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


class BacktestEngine:
    def __init__(self, config: AppConfig):
        self.config = config

    def run(
        self,
        candles: Sequence[Candle],
        signals: Sequence[SignalCandidate],
        funding: Optional[FundingSeries] = None,
        mark_candles: Optional[Sequence[Candle]] = None,
    ) -> BacktestReport:
        candles = sorted(candles, key=lambda item: item.open_time_ms)
        if not candles:
            return BacktestReport()
        if any(candle.symbol != candles[0].symbol for candle in candles):
            raise ValueError("backtest input must contain one symbol")

        mark_by_open_time = {
            candle.open_time_ms: candle for candle in (mark_candles or [])
        }

        delay = self.config.notifications.entry_delay_bars
        signal_by_entry_index = {
            signal.entry_index + 1 + delay: signal for signal in signals
        }
        active: list[_OpenPosition] = []
        report = BacktestReport()
        realized_pnl = 0.0
        current_day: Optional[str] = None
        day_start_equity = self.config.risk.account_equity
        last_mark_price = candles[0].open

        for index, candle in enumerate(candles):
            timestamp = candle.open_time_ms
            mark_candle = mark_by_open_time.get(candle.open_time_ms, candle)
            new_day = day_key(timestamp, self.config.risk.reset_timezone)
            if current_day != new_day:
                current_day = new_day
                day_start_equity = self._equity(
                    realized_pnl, active, last_mark_price, timestamp, funding
                )

            closed = self._close_positions_hit(active, index, candle, mark_candle, funding)
            for trade in closed:
                report.trades.append(trade)
                realized_pnl += trade.net_pnl
            active = [position for position in active if position not in self._closed_positions]
            self._closed_positions = []

            if index in signal_by_entry_index:
                signal = signal_by_entry_index[index]
                equity_before_entry = self._equity(
                    realized_pnl, active, mark_candle.close, timestamp, funding
                )
                if equity_before_entry <= day_start_equity - self.config.risk.daily_loss_limit:
                    report.skipped_by_daily_limit += 1
                elif len(active) >= self.config.risk.max_positions:
                    report.skipped_by_position_limit += 1
                elif any(
                    position.signal.symbol == signal.symbol
                    and position.signal.direction is signal.direction
                    for position in active
                ):
                    report.skipped_by_position_limit += 1
                else:
                    atr = signal.stop_distance / max(
                        self.config.strategy.atr_multiplier,
                        1e-12,
                    )
                    deviation_limit = (
                        self.config.notifications.max_entry_deviation_atr * atr
                    )
                    rejected_by_deviation = (
                        deviation_limit > 0
                        and abs(candle.open - signal.entry_price) > deviation_limit
                    )
                    if rejected_by_deviation:
                        report.skipped_by_entry_deviation += 1
                        position = None
                    else:
                        position = self._open_position(signal, index, candle)
                    if position is None and not rejected_by_deviation:
                        report.skipped_by_entry_risk += 1
                    elif position is not None:
                        active.append(position)
                        closed = self._close_positions_hit(
                            active, index, candle, mark_candle, funding
                        )
                        for trade in closed:
                            report.trades.append(trade)
                            realized_pnl += trade.net_pnl
                        active = [
                            position for position in active if position not in self._closed_positions
                        ]
                        self._closed_positions = []

            last_mark_price = mark_candle.close
            report.equity_curve.append(
                (
                    candle.close_time_ms,
                    self._equity(realized_pnl, active, last_mark_price, candle.close_time_ms, funding),
                )
            )

        if active:
            last = candles[-1]
            last_mark = mark_by_open_time.get(last.open_time_ms, last)
            closed = self._close_positions_at_time(
                active,
                last_mark.close,
                last.close_time_ms,
                "TIMEOUT",
                funding,
            )
            report.trades.extend(closed)
            active.clear()
        return report

    def _open_position(
        self,
        signal: SignalCandidate,
        index: int,
        candle: Candle,
    ) -> Optional[_OpenPosition]:
        entry_price = adverse_entry_price(
            signal.direction, candle.open, self.config.costs.slippage_rate
        )
        if signal.direction is Direction.LONG:
            stop = entry_price - signal.stop_distance
            take_profit = entry_price + signal.stop_distance * self.config.strategy.reward_risk
        else:
            stop = entry_price + signal.stop_distance
            take_profit = entry_price - signal.stop_distance * self.config.strategy.reward_risk
        decision = risk_check(
            entry_price,
            stop,
            self.config.risk,
            self.config.costs,
            signal.max_hold_bars,
        )
        if not decision.accepted:
            return None
        quantity = signal.notional / entry_price
        entry_fee = entry_price * quantity * self.config.costs.taker_fee_rate
        entry_slippage_cost = abs(entry_price - candle.open) * quantity
        return _OpenPosition(
            signal=signal,
            entry_index=index,
            entry_time_ms=candle.open_time_ms,
            entry_price=entry_price,
            stop_price=stop,
            take_profit_price=take_profit,
            quantity=quantity,
            entry_fee=entry_fee,
            entry_slippage_cost=entry_slippage_cost,
            mfe_price=entry_price,
            mae_price=entry_price,
            break_even_armed=False,
            initial_quantity=quantity,
            partial_closed=False,
            trailing_armed=False,
            trailing_extreme_price=entry_price,
            realized_raw_pnl=0.0,
            realized_exit_fee=0.0,
            realized_funding_pnl=0.0,
            realized_slippage_cost=0.0,
        )

    def _partial_take_profit_enabled(self) -> bool:
        fraction = self.config.strategy.partial_take_profit_fraction
        return (
            self.config.strategy.partial_take_profit_r > 0
            and 0 < fraction < 1
            and self.config.strategy.trailing_distance_r > 0
        )

    def _close_partial_position(
        self,
        position: _OpenPosition,
        raw_exit: float,
        exit_time_ms: int,
        funding: Optional[FundingSeries],
    ) -> None:
        fraction = self.config.strategy.partial_take_profit_fraction
        partial_quantity = position.initial_quantity * fraction
        partial_quantity = min(partial_quantity, position.quantity)
        if partial_quantity <= 0:
            return
        exit_price = adverse_exit_price(
            position.signal.direction, raw_exit, self.config.costs.slippage_rate
        )
        position.realized_raw_pnl += directional_pnl(
            position.signal.direction,
            position.entry_price,
            raw_exit,
            partial_quantity,
        )
        position.realized_exit_fee += (
            exit_price * partial_quantity * self.config.costs.taker_fee_rate
        )
        position.realized_slippage_cost += abs(exit_price - raw_exit) * partial_quantity
        partial_notional = position.signal.notional * (
            partial_quantity / position.initial_quantity
        )
        if funding:
            position.realized_funding_pnl += funding.pnl_between(
                position.signal.direction,
                partial_notional,
                position.entry_time_ms,
                exit_time_ms,
            )
        position.quantity -= partial_quantity
        position.partial_closed = True
        position.stop_price = position.entry_price + (
            position.signal.stop_distance
            * self.config.strategy.break_even_offset_r
            * position.signal.direction.sign
        )

    def _update_trailing_stop(
        self,
        position: _OpenPosition,
        trigger_candle: Candle,
    ) -> None:
        if not position.partial_closed or self.config.strategy.trailing_distance_r <= 0:
            return
        if position.signal.direction is Direction.LONG:
            favorable_move = trigger_candle.high - position.entry_price
            position.trailing_extreme_price = max(
                position.trailing_extreme_price, trigger_candle.high
            )
        else:
            favorable_move = position.entry_price - trigger_candle.low
            position.trailing_extreme_price = min(
                position.trailing_extreme_price, trigger_candle.low
            )
        activation = self.config.strategy.trailing_activation_r
        if favorable_move < position.signal.stop_distance * max(activation, 0.0):
            return
        position.trailing_armed = True
        trailing_distance = (
            position.signal.stop_distance * self.config.strategy.trailing_distance_r
        )
        if position.signal.direction is Direction.LONG:
            candidate_stop = position.trailing_extreme_price - trailing_distance
            position.stop_price = max(position.stop_price, candidate_stop)
        else:
            candidate_stop = position.trailing_extreme_price + trailing_distance
            position.stop_price = min(position.stop_price, candidate_stop)

    def _close_positions_hit(
        self,
        active: list[_OpenPosition],
        index: int,
        candle: Candle,
        trigger_candle: Candle,
        funding: Optional[FundingSeries],
    ) -> list[BacktestTrade]:
        closed: list[BacktestTrade] = []
        self._closed_positions = []
        for position in active:
            if position.signal.direction is Direction.LONG:
                position.mfe_price = max(position.mfe_price, trigger_candle.high)
                position.mae_price = min(position.mae_price, trigger_candle.low)
            else:
                position.mfe_price = min(position.mfe_price, trigger_candle.low)
                position.mae_price = max(position.mae_price, trigger_candle.high)
            outcome: Optional[str] = None
            raw_exit: Optional[float] = None
            if position.signal.direction is Direction.LONG:
                if trigger_candle.low <= position.stop_price:
                    outcome = "BE" if position.break_even_armed else "SL"
                    raw_exit = position.stop_price
                elif (
                    self._partial_take_profit_enabled()
                    and not position.partial_closed
                    and trigger_candle.high
                    >= position.entry_price
                    + position.signal.stop_distance
                    * self.config.strategy.partial_take_profit_r
                ):
                    self._close_partial_position(
                        position,
                        position.entry_price
                        + position.signal.stop_distance
                        * self.config.strategy.partial_take_profit_r,
                        candle.close_time_ms,
                        funding,
                    )
                elif trigger_candle.high >= position.take_profit_price:
                    outcome, raw_exit = "TP", position.take_profit_price
            else:
                if trigger_candle.high >= position.stop_price:
                    outcome = "BE" if position.break_even_armed else "SL"
                    raw_exit = position.stop_price
                elif (
                    self._partial_take_profit_enabled()
                    and not position.partial_closed
                    and trigger_candle.low
                    <= position.entry_price
                    - position.signal.stop_distance
                    * self.config.strategy.partial_take_profit_r
                ):
                    self._close_partial_position(
                        position,
                        position.entry_price
                        - position.signal.stop_distance
                        * self.config.strategy.partial_take_profit_r,
                        candle.close_time_ms,
                        funding,
                    )
                elif trigger_candle.low <= position.take_profit_price:
                    outcome, raw_exit = "TP", position.take_profit_price

            if outcome is None and index - position.entry_index >= position.signal.max_hold_bars:
                outcome, raw_exit = "TIMEOUT", candle.close
            if outcome is None:
                trigger_r = self.config.strategy.break_even_trigger_r
                if trigger_r > 0 and not position.break_even_armed:
                    favorable_move = (
                        (trigger_candle.high - position.entry_price)
                        * position.signal.direction.sign
                        if position.signal.direction is Direction.LONG
                        else (position.entry_price - trigger_candle.low)
                    )
                    if favorable_move >= position.signal.stop_distance * trigger_r:
                        position.stop_price = position.entry_price + (
                            position.signal.stop_distance
                            * self.config.strategy.break_even_offset_r
                            * position.signal.direction.sign
                        )
                        position.break_even_armed = True
            if outcome is None:
                self._update_trailing_stop(position, trigger_candle)
            if outcome is not None and raw_exit is not None:
                if position.partial_closed:
                    if outcome in {"SL", "BE"}:
                        outcome = "PARTIAL_TP_TRAIL" if position.trailing_armed else "PARTIAL_TP_BE"
                    elif outcome == "TIMEOUT":
                        outcome = "PARTIAL_TP_TIMEOUT"
                closed.append(
                    self._close_position(position, raw_exit, candle.close_time_ms, outcome, funding)
                )
                self._closed_positions.append(position)
        return closed

    def _close_positions_at_time(
        self,
        positions: Sequence[_OpenPosition],
        raw_exit: float,
        exit_time_ms: int,
        outcome: str,
        funding: Optional[FundingSeries],
    ) -> list[BacktestTrade]:
        return [
            self._close_position(position, raw_exit, exit_time_ms, outcome, funding)
            for position in positions
        ]

    def _close_position(
        self,
        position: _OpenPosition,
        raw_exit: float,
        exit_time_ms: int,
        outcome: str,
        funding: Optional[FundingSeries],
    ) -> BacktestTrade:
        exit_price = adverse_exit_price(
            position.signal.direction, raw_exit, self.config.costs.slippage_rate
        )
        raw_pnl = position.realized_raw_pnl + directional_pnl(
            position.signal.direction,
            position.entry_price,
            raw_exit,
            position.quantity,
        )
        exit_fee = exit_price * position.quantity * self.config.costs.taker_fee_rate
        exit_slippage_cost = abs(exit_price - raw_exit) * position.quantity
        remaining_notional = position.signal.notional * (
            position.quantity / position.initial_quantity
        )
        funding_pnl = (
            position.realized_funding_pnl + funding.pnl_between(
                position.signal.direction,
                remaining_notional,
                position.entry_time_ms,
                exit_time_ms,
            )
            if funding
            else position.realized_funding_pnl
        )
        fees = position.entry_fee + position.realized_exit_fee + exit_fee
        slippage_cost = (
            position.entry_slippage_cost
            + position.realized_slippage_cost
            + exit_slippage_cost
        )
        net_pnl = raw_pnl - fees - slippage_cost + funding_pnl
        favorable_move = (
            position.mfe_price - position.entry_price
        ) * position.signal.direction.sign
        adverse_move = (
            position.mae_price - position.entry_price
        ) * position.signal.direction.sign
        stop_distance = max(position.signal.stop_distance, 1e-12)
        bars_held = max(
            1,
            (exit_time_ms - position.entry_time_ms) // (5 * 60 * 1000),
        )
        return BacktestTrade(
            symbol=position.signal.symbol,
            direction=position.signal.direction,
            signal_time_ms=position.signal.signal_time_ms,
            entry_time_ms=position.entry_time_ms,
            exit_time_ms=exit_time_ms,
            entry_price=position.entry_price,
            exit_price=exit_price,
            stop_price=position.stop_price,
            take_profit_price=position.take_profit_price,
            outcome=outcome,
            raw_pnl=raw_pnl,
            fees=fees,
            funding_pnl=funding_pnl,
            slippage_cost=slippage_cost,
            net_pnl=net_pnl,
            risk_unit=position.signal.planned_loss,
            score=position.signal.score,
            estimated_cost=position.signal.estimated_cost,
            bars_held=bars_held,
            mfe_r=favorable_move / stop_distance,
            mae_r=adverse_move / stop_distance,
        )

    def _equity(
        self,
        realized_pnl: float,
        active: Sequence[_OpenPosition],
        mark_price: float,
        timestamp_ms: int,
        funding: Optional[FundingSeries],
    ) -> float:
        unrealized = 0.0
        for position in active:
            raw = directional_pnl(
                position.signal.direction,
                position.entry_price,
                mark_price,
                position.quantity,
            )
            exit_fee = mark_price * position.quantity * self.config.costs.taker_fee_rate
            exit_slippage = mark_price * position.quantity * self.config.costs.slippage_rate
            funding_value = (
                funding.pnl_between(
                    position.signal.direction,
                    position.signal.notional,
                    position.entry_time_ms,
                    timestamp_ms,
                )
                if funding
                else 0.0
            )
            unrealized += raw - position.entry_fee - exit_fee - exit_slippage + funding_value
        return self.config.risk.account_equity + realized_pnl + unrealized
