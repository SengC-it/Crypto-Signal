from __future__ import annotations

import json
import math
import os
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable

from .config import AppConfig
from .live import MarkSnapshot
from .models import BacktestTrade, Candle, Direction, FundingRate, SignalCandidate
from .risk import (
    adverse_entry_price,
    adverse_exit_price,
    day_key,
    directional_pnl,
    funding_pnl,
    risk_check,
)


BAR_MS = 5 * 60 * 1000


def signal_key(signal: SignalCandidate) -> str:
    return f"{signal.symbol}:{signal.direction.value}:{signal.signal_time_ms}"


@dataclass
class ShadowPosition:
    position_id: str
    symbol: str
    direction: Direction
    signal_time_ms: int
    entry_time_ms: int
    entry_price: float
    stop_price: float
    take_profit_price: float
    stop_distance: float
    max_hold_bars: int
    margin: float
    leverage: float
    notional: float
    planned_loss: float
    score: float
    estimated_cost: float
    initial_quantity: float
    quantity: float
    entry_fee: float
    entry_slippage_cost: float
    realized_raw_pnl: float = 0.0
    realized_exit_fee: float = 0.0
    realized_funding_pnl: float = 0.0
    realized_slippage_cost: float = 0.0
    partial_closed: bool = False
    break_even_armed: bool = False
    trailing_armed: bool = False
    trailing_extreme_price: float = 0.0
    mfe_price: float = 0.0
    mae_price: float = 0.0
    last_bar_open_time_ms: int = 0
    last_funding_time_ms: int = 0


@dataclass
class PendingSignal:
    signal: SignalCandidate
    observed_time_ms: int
    target_entry_time_ms: int
    expires_time_ms: int


@dataclass
class ShadowLedger:
    """Persistent paper-trading state for the live scanner.

    The ledger is deliberately independent from the Binance client.  A scan
    cycle supplies closed candles, mark snapshots, funding events, and signal
    candidates; the same state machine can therefore be driven by fixtures in
    tests or by the public REST scanner.
    """

    config: AppConfig
    positions: dict[str, ShadowPosition] = field(default_factory=dict)
    closed_trades: list[BacktestTrade] = field(default_factory=list)
    seen_signal_keys: set[str] = field(default_factory=set)
    signal_events: list[dict[str, object]] = field(default_factory=list)
    pending_signals: dict[str, PendingSignal] = field(default_factory=dict)
    email_outbox: list[dict[str, object]] = field(default_factory=list)
    trade_reviews: list[dict[str, object]] = field(default_factory=list)
    equity_curve: list[dict[str, object]] = field(default_factory=list)
    daily_realized_pnl: dict[str, float] = field(default_factory=dict)
    current_day: str | None = None
    last_run_time_ms: int = 0
    cycle_count: int = 0
    run_errors: list[dict[str, object]] = field(default_factory=list)

    @classmethod
    def fresh(cls, config: AppConfig) -> "ShadowLedger":
        return cls(config=config)

    @property
    def realized_net_pnl(self) -> float:
        return sum(trade.net_pnl for trade in self.closed_trades)

    def _ensure_day(self, timestamp_ms: int) -> str:
        current = day_key(timestamp_ms, self.config.risk.reset_timezone)
        self.current_day = current
        self.daily_realized_pnl.setdefault(current, 0.0)
        return current

    def _mark_price(
        self,
        symbol: str,
        candles: dict[str, Candle],
        marks: dict[str, MarkSnapshot],
    ) -> float | None:
        snapshot = marks.get(symbol)
        if snapshot and snapshot.mark_price > 0:
            return snapshot.mark_price
        candle = candles.get(symbol)
        return candle.close if candle and candle.close > 0 else None

    def _position_unrealized(self, position: ShadowPosition, mark_price: float) -> float:
        raw_pnl = position.realized_raw_pnl + directional_pnl(
            position.direction,
            position.entry_price,
            mark_price,
            position.quantity,
        )
        exit_fee = mark_price * position.quantity * self.config.costs.taker_fee_rate
        exit_slippage = mark_price * position.quantity * self.config.costs.slippage_rate
        return (
            raw_pnl
            - position.entry_fee
            - position.realized_exit_fee
            - exit_fee
            - position.entry_slippage_cost
            - position.realized_slippage_cost
            - exit_slippage
            + position.realized_funding_pnl
        )

    def _open_risk_remaining(self) -> float:
        total = 0.0
        for position in self.positions.values():
            fraction = position.quantity / max(position.initial_quantity, 1e-12)
            total += max(position.planned_loss * fraction, 0.0)
        return total

    def daily_loss_exposure(
        self,
        timestamp_ms: int,
        candles: dict[str, Candle],
        marks: dict[str, MarkSnapshot],
    ) -> dict[str, float]:
        current_day = self._ensure_day(timestamp_ms)
        realized = self.daily_realized_pnl.get(current_day, 0.0)
        unrealized = sum(
            self._position_unrealized(position, mark)
            for position in self.positions.values()
            if (mark := self._mark_price(position.symbol, candles, marks)) is not None
        )
        realized_loss = max(0.0, -realized)
        unrealized_loss = max(0.0, -unrealized)
        open_risk = self._open_risk_remaining()
        return {
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "realized_loss": realized_loss,
            "unrealized_loss": unrealized_loss,
            "open_risk": open_risk,
            "used": realized_loss + unrealized_loss + open_risk,
        }

    def _append_signal_event(self, event: dict[str, object]) -> None:
        self.signal_events.append(event)
        if len(self.signal_events) > 20_000:
            del self.signal_events[: len(self.signal_events) - 20_000]

    def _email_eligible(self, tier: str) -> bool:
        rank = {"C": 1, "B": 2, "A": 3}
        return rank.get(tier, 0) >= rank.get(
            self.config.notifications.min_email_tier,
            3,
        )

    def _queue_email(self, signal: SignalCandidate, tier: str, now_ms: int) -> bool:
        formal = self._email_eligible(tier)
        shadow = (
            self.config.notifications.mode == "shadow"
            and self.config.notifications.queue_shadow_b
            and tier == "B"
        )
        if not (formal or shadow):
            return False
        if any(
            position.symbol == signal.symbol and position.direction is signal.direction
            for position in self.positions.values()
        ) or any(
            pending.signal.symbol == signal.symbol
            and pending.signal.direction is signal.direction
            for pending in self.pending_signals.values()
        ):
            return False
        key = signal_key(signal)
        idempotency_key = (
            f"email:{self.config.notifications.strategy_version}:{key}"
        )
        if any(item.get("idempotency_key") == idempotency_key for item in self.email_outbox):
            return False
        label = tier if formal else f"SHADOW-{tier}"
        self.email_outbox.append(
            {
                "idempotency_key": idempotency_key,
                "signal_key": key,
                "strategy_version": self.config.notifications.strategy_version,
                "status": "PENDING",
                "tier": tier,
                "shadow": not formal,
                "created_at_ms": now_ms,
                "sender_display_name": self.config.notifications.sender_display_name,
                "subject": f"[{label}] {signal.symbol} {signal.direction.value} {signal.score:.1f}",
                "payload": {
                    "symbol": signal.symbol,
                    "direction": signal.direction.value,
                    "score": signal.score,
                    "reference_entry": signal.entry_price,
                    "stop_price": signal.stop_price,
                    "take_profit_price": signal.take_profit_price,
                    "planned_loss": signal.planned_loss,
                    "valid_for_bars": self.config.notifications.valid_for_bars,
                },
            }
        )
        return True

    def _record_trade_review(self, trade: BacktestTrade) -> None:
        key = f"{trade.symbol}:{trade.direction.value}:{trade.signal_time_ms}"
        if any(item.get("signal_key") == key for item in self.trade_reviews):
            return
        self.trade_reviews.append(
            {
                "signal_key": key,
                "strategy_version": self.config.notifications.strategy_version,
                "symbol": trade.symbol,
                "direction": trade.direction.value,
                "signal_time_ms": trade.signal_time_ms,
                "entry_time_ms": trade.entry_time_ms,
                "exit_time_ms": trade.exit_time_ms,
                "outcome": trade.outcome,
                "net_pnl": trade.net_pnl,
                "r_multiple": trade.r_multiple,
                "raw_pnl": trade.raw_pnl,
                "fees": trade.fees,
                "funding_pnl": trade.funding_pnl,
                "slippage_cost": trade.slippage_cost,
                "bars_held": trade.bars_held,
                "mfe_r": trade.mfe_r,
                "mae_r": trade.mae_r,
                "reviewed_at_ms": trade.exit_time_ms,
            }
        )

    def _apply_funding(
        self,
        position: ShadowPosition,
        rates: Iterable[FundingRate],
        now_ms: int,
    ) -> int:
        applied = 0
        for item in sorted(rates, key=lambda rate: rate.funding_time_ms):
            if item.funding_time_ms <= position.last_funding_time_ms:
                continue
            if item.funding_time_ms > now_ms:
                continue
            notional = position.notional * (
                position.quantity / max(position.initial_quantity, 1e-12)
            )
            position.realized_funding_pnl += funding_pnl(
                position.direction,
                notional,
                item.rate,
            )
            position.last_funding_time_ms = item.funding_time_ms
            applied += 1
        return applied

    def _partial_take_profit_enabled(self) -> bool:
        fraction = self.config.strategy.partial_take_profit_fraction
        return (
            self.config.strategy.partial_take_profit_r > 0
            and 0 < fraction < 1
            and self.config.strategy.trailing_distance_r > 0
        )

    def _close_partial_position(
        self,
        position: ShadowPosition,
        raw_exit: float,
        exit_time_ms: int,
    ) -> None:
        fraction = self.config.strategy.partial_take_profit_fraction
        partial_quantity = min(
            position.initial_quantity * fraction,
            position.quantity,
        )
        if partial_quantity <= 0:
            return
        exit_price = adverse_exit_price(
            position.direction,
            raw_exit,
            self.config.costs.slippage_rate,
        )
        position.realized_raw_pnl += directional_pnl(
            position.direction,
            position.entry_price,
            raw_exit,
            partial_quantity,
        )
        position.realized_exit_fee += (
            exit_price * partial_quantity * self.config.costs.taker_fee_rate
        )
        position.realized_slippage_cost += abs(exit_price - raw_exit) * partial_quantity
        position.quantity -= partial_quantity
        position.partial_closed = True
        position.stop_price = position.entry_price + (
            position.stop_distance
            * self.config.strategy.break_even_offset_r
            * position.direction.sign
        )
        position.break_even_armed = True

    def _update_trailing_stop(
        self,
        position: ShadowPosition,
        candle: Candle,
    ) -> None:
        if not position.partial_closed or self.config.strategy.trailing_distance_r <= 0:
            return
        if position.direction is Direction.LONG:
            favorable_move = candle.high - position.entry_price
            position.trailing_extreme_price = max(
                position.trailing_extreme_price,
                candle.high,
            )
        else:
            favorable_move = position.entry_price - candle.low
            position.trailing_extreme_price = min(
                position.trailing_extreme_price,
                candle.low,
            )
        activation = max(self.config.strategy.trailing_activation_r, 0.0)
        if favorable_move < position.stop_distance * activation:
            return
        position.trailing_armed = True
        distance = position.stop_distance * self.config.strategy.trailing_distance_r
        if position.direction is Direction.LONG:
            position.stop_price = max(
                position.stop_price,
                position.trailing_extreme_price - distance,
            )
        else:
            position.stop_price = min(
                position.stop_price,
                position.trailing_extreme_price + distance,
            )

    def _close_position(
        self,
        position: ShadowPosition,
        raw_exit: float,
        exit_time_ms: int,
        outcome: str,
    ) -> BacktestTrade:
        exit_price = adverse_exit_price(
            position.direction,
            raw_exit,
            self.config.costs.slippage_rate,
        )
        raw_pnl = position.realized_raw_pnl + directional_pnl(
            position.direction,
            position.entry_price,
            raw_exit,
            position.quantity,
        )
        exit_fee = exit_price * position.quantity * self.config.costs.taker_fee_rate
        exit_slippage = abs(exit_price - raw_exit) * position.quantity
        fees = position.entry_fee + position.realized_exit_fee + exit_fee
        slippage_cost = (
            position.entry_slippage_cost
            + position.realized_slippage_cost
            + exit_slippage
        )
        net_pnl = raw_pnl - fees - slippage_cost + position.realized_funding_pnl
        favorable_move = (
            position.mfe_price - position.entry_price
        ) * position.direction.sign
        adverse_move = (
            position.mae_price - position.entry_price
        ) * position.direction.sign
        return BacktestTrade(
            symbol=position.symbol,
            direction=position.direction,
            signal_time_ms=position.signal_time_ms,
            entry_time_ms=position.entry_time_ms,
            exit_time_ms=exit_time_ms,
            entry_price=position.entry_price,
            exit_price=exit_price,
            stop_price=position.stop_price,
            take_profit_price=position.take_profit_price,
            outcome=outcome,
            raw_pnl=raw_pnl,
            fees=fees,
            funding_pnl=position.realized_funding_pnl,
            slippage_cost=slippage_cost,
            net_pnl=net_pnl,
            risk_unit=position.planned_loss,
            score=position.score,
            estimated_cost=position.estimated_cost,
            bars_held=max(1, (exit_time_ms - position.entry_time_ms) // BAR_MS),
            mfe_r=favorable_move / max(position.stop_distance, 1e-12),
            mae_r=adverse_move / max(position.stop_distance, 1e-12),
        )

    def _process_position_bar(
        self,
        position: ShadowPosition,
        candle: Candle,
    ) -> BacktestTrade | None:
        if candle.open_time_ms <= position.last_bar_open_time_ms:
            return None
        if position.direction is Direction.LONG:
            position.mfe_price = max(position.mfe_price, candle.high)
            position.mae_price = min(position.mae_price, candle.low)
        else:
            position.mfe_price = min(position.mfe_price, candle.low)
            position.mae_price = max(position.mae_price, candle.high)

        outcome: str | None = None
        raw_exit: float | None = None
        if position.direction is Direction.LONG:
            if candle.low <= position.stop_price:
                outcome = "BE" if position.break_even_armed else "SL"
                raw_exit = position.stop_price
            elif (
                self._partial_take_profit_enabled()
                and not position.partial_closed
                and candle.high
                >= position.entry_price
                + position.stop_distance
                * self.config.strategy.partial_take_profit_r
            ):
                self._close_partial_position(
                    position,
                    position.entry_price
                    + position.stop_distance
                    * self.config.strategy.partial_take_profit_r,
                    candle.close_time_ms,
                )
            elif candle.high >= position.take_profit_price:
                outcome, raw_exit = "TP", position.take_profit_price
        else:
            if candle.high >= position.stop_price:
                outcome = "BE" if position.break_even_armed else "SL"
                raw_exit = position.stop_price
            elif (
                self._partial_take_profit_enabled()
                and not position.partial_closed
                and candle.low
                <= position.entry_price
                - position.stop_distance
                * self.config.strategy.partial_take_profit_r
            ):
                self._close_partial_position(
                    position,
                    position.entry_price
                    - position.stop_distance
                    * self.config.strategy.partial_take_profit_r,
                    candle.close_time_ms,
                )
            elif candle.low <= position.take_profit_price:
                outcome, raw_exit = "TP", position.take_profit_price

        bars_held = max(1, (candle.close_time_ms - position.entry_time_ms) // BAR_MS)
        if outcome is None and bars_held >= position.max_hold_bars:
            outcome, raw_exit = "TIMEOUT", candle.close
        if outcome is None:
            trigger = self.config.strategy.break_even_trigger_r
            if trigger > 0 and not position.break_even_armed:
                favorable_move = (
                    candle.high - position.entry_price
                    if position.direction is Direction.LONG
                    else position.entry_price - candle.low
                )
                if favorable_move >= position.stop_distance * trigger:
                    position.stop_price = position.entry_price + (
                        position.stop_distance
                        * self.config.strategy.break_even_offset_r
                        * position.direction.sign
                    )
                    position.break_even_armed = True
        if outcome is None:
            self._update_trailing_stop(position, candle)
        position.last_bar_open_time_ms = candle.open_time_ms
        if outcome is None or raw_exit is None:
            return None
        if position.partial_closed:
            if outcome in {"SL", "BE"}:
                outcome = "PARTIAL_TP_TRAIL" if position.trailing_armed else "PARTIAL_TP_BE"
            elif outcome == "TIMEOUT":
                outcome = "PARTIAL_TP_TIMEOUT"
        return self._close_position(position, raw_exit, candle.close_time_ms, outcome)

    def _accept_signal(
        self,
        signal: SignalCandidate,
        now_ms: int,
        candles: dict[str, Candle],
        marks: dict[str, MarkSnapshot],
        raw_entry_price: float | None = None,
        last_bar_open_time_ms: int | None = None,
    ) -> tuple[ShadowPosition | None, str]:
        if signal.symbol not in marks:
            return None, "missing_mark_price"
        if len(self.positions) >= self.config.risk.max_positions:
            return None, "max_positions"
        if any(
            position.symbol == signal.symbol and position.direction is signal.direction
            for position in self.positions.values()
        ):
            return None, "same_symbol_direction_active"

        exposure = self.daily_loss_exposure(now_ms, candles, marks)
        if exposure["used"] + max(signal.planned_loss, 0.0) > self.config.risk.daily_loss_limit:
            return None, "daily_loss_limit"
        if self.account_equity(candles, marks) - max(signal.planned_loss, 0.0) <= 0:
            return None, "account_floor"

        raw_entry = raw_entry_price if raw_entry_price is not None else signal.entry_price
        atr = signal.stop_distance / max(self.config.strategy.atr_multiplier, 1e-12)
        deviation_limit = self.config.notifications.max_entry_deviation_atr * atr
        if deviation_limit > 0 and abs(raw_entry - signal.entry_price) > deviation_limit:
            return None, "entry_deviation"
        entry_price = adverse_entry_price(
            signal.direction,
            raw_entry,
            self.config.costs.slippage_rate,
        )
        stop_price = entry_price - signal.stop_distance * signal.direction.sign
        decision = risk_check(
            entry_price,
            stop_price,
            self.config.risk,
            self.config.costs,
            signal.max_hold_bars,
        )
        if not decision.accepted:
            return None, "entry_risk"
        quantity = decision.notional / entry_price
        entry_fee = entry_price * quantity * self.config.costs.taker_fee_rate
        entry_slippage = abs(entry_price - raw_entry) * quantity
        take_profit = entry_price + (
            signal.stop_distance
            * self.config.strategy.reward_risk
            * signal.direction.sign
        )
        candle = candles.get(signal.symbol)
        last_bar = (
            last_bar_open_time_ms
            if last_bar_open_time_ms is not None
            else (candle.open_time_ms if candle else signal.signal_time_ms)
        )
        position = ShadowPosition(
            position_id=signal_key(signal),
            symbol=signal.symbol,
            direction=signal.direction,
            signal_time_ms=signal.signal_time_ms,
            entry_time_ms=now_ms,
            entry_price=entry_price,
            stop_price=stop_price,
            take_profit_price=take_profit,
            stop_distance=signal.stop_distance,
            max_hold_bars=signal.max_hold_bars,
            margin=signal.margin,
            leverage=signal.leverage,
            notional=decision.notional,
            planned_loss=decision.planned_loss,
            score=signal.score,
            estimated_cost=decision.estimated_cost,
            initial_quantity=quantity,
            quantity=quantity,
            entry_fee=entry_fee,
            entry_slippage_cost=entry_slippage,
            trailing_extreme_price=entry_price,
            mfe_price=entry_price,
            mae_price=entry_price,
            last_bar_open_time_ms=last_bar,
            last_funding_time_ms=now_ms,
        )
        return position, "accepted"

    def account_equity(
        self,
        candles: dict[str, Candle],
        marks: dict[str, MarkSnapshot],
    ) -> float:
        return self.config.risk.account_equity + self.realized_net_pnl + sum(
            self._position_unrealized(position, mark)
            for position in self.positions.values()
            if (mark := self._mark_price(position.symbol, candles, marks)) is not None
        )

    def _record_equity(
        self,
        timestamp_ms: int,
        candles: dict[str, Candle],
        marks: dict[str, MarkSnapshot],
    ) -> None:
        unrealized = sum(
            self._position_unrealized(position, mark)
            for position in self.positions.values()
            if (mark := self._mark_price(position.symbol, candles, marks)) is not None
        )
        self.equity_curve.append(
            {
                "timestamp_ms": timestamp_ms,
                "equity": self.config.risk.account_equity + self.realized_net_pnl + unrealized,
                "realized_pnl": self.realized_net_pnl,
                "unrealized_pnl": unrealized,
                "open_positions": len(self.positions),
            }
        )
        if len(self.equity_curve) > 50_000:
            del self.equity_curve[: len(self.equity_curve) - 50_000]

    def apply_cycle(
        self,
        candles: dict[str, Candle],
        marks: dict[str, MarkSnapshot],
        signals: Iterable[SignalCandidate] = (),
        funding_events: dict[str, list[FundingRate]] | None = None,
        position_candles: dict[str, list[Candle]] | None = None,
        trigger_candles: dict[str, list[Candle]] | None = None,
        now_ms: int | None = None,
    ) -> dict[str, object]:
        timestamp_ms = int(now_ms or max(
            [candle.close_time_ms for candle in candles.values()] or [0]
        ))
        self._ensure_day(timestamp_ms)
        funding_events = funding_events or {}
        position_candles = position_candles or {}
        trigger_candles = trigger_candles or {}
        closed_before = len(self.closed_trades)
        funding_count = 0
        accepted = 0
        suppressed = 0

        for position_id, position in list(self.positions.items()):
            funding_count += self._apply_funding(
                position,
                funding_events.get(position.symbol, []),
                timestamp_ms,
            )
            stream = position_candles.get(position.symbol)
            if stream is None:
                candle = candles.get(position.symbol)
                stream = [candle] if candle is not None else []
            mark_by_open = {
                candle.open_time_ms: candle
                for candle in trigger_candles.get(position.symbol, [])
            }
            trade: BacktestTrade | None = None
            for candle in stream:
                trigger_candle = mark_by_open.get(candle.open_time_ms, candle)
                trade = self._process_position_bar(position, trigger_candle)
                if trade is not None:
                    break
            if trade is None:
                continue
            self.closed_trades.append(trade)
            self._record_trade_review(trade)
            exit_day = self._ensure_day(trade.exit_time_ms)
            self.daily_realized_pnl[exit_day] = (
                self.daily_realized_pnl.get(exit_day, 0.0) + trade.net_pnl
            )
            del self.positions[position_id]

        for key, pending in list(self.pending_signals.items()):
            stream = sorted(
                position_candles.get(pending.signal.symbol, []),
                key=lambda candle: candle.open_time_ms,
            )
            entry_candle = next(
                (
                    candle
                    for candle in stream
                    if pending.target_entry_time_ms
                    <= candle.open_time_ms
                    <= pending.expires_time_ms
                ),
                None,
            )
            if entry_candle is None:
                if timestamp_ms > pending.expires_time_ms:
                    for event in reversed(self.signal_events):
                        if event.get("signal_key") == key:
                            event["reason"] = "entry_expired"
                            break
                    del self.pending_signals[key]
                    suppressed += 1
                continue
            position, reason = self._accept_signal(
                pending.signal,
                entry_candle.open_time_ms,
                candles,
                marks,
                raw_entry_price=entry_candle.open,
                last_bar_open_time_ms=entry_candle.open_time_ms - BAR_MS,
            )
            for event in reversed(self.signal_events):
                if event.get("signal_key") == key:
                    event["accepted"] = position is not None
                    event["reason"] = reason
                    event["actual_entry_time_ms"] = entry_candle.open_time_ms
                    event["actual_entry_price"] = entry_candle.open
                    break
            del self.pending_signals[key]
            if position is None:
                suppressed += 1
                continue
            self.positions[position.position_id] = position
            accepted += 1
            mark_by_open = {
                candle.open_time_ms: candle
                for candle in trigger_candles.get(position.symbol, [])
            }
            for candle in stream:
                if candle.open_time_ms < entry_candle.open_time_ms:
                    continue
                trade = self._process_position_bar(
                    position,
                    mark_by_open.get(candle.open_time_ms, candle),
                )
                if trade is None:
                    continue
                self.closed_trades.append(trade)
                self._record_trade_review(trade)
                exit_day = self._ensure_day(trade.exit_time_ms)
                self.daily_realized_pnl[exit_day] = (
                    self.daily_realized_pnl.get(exit_day, 0.0) + trade.net_pnl
                )
                del self.positions[position.position_id]
                break

        ordered_signals = sorted(
            list(signals),
            key=lambda signal: (signal.score, signal.signal_time_ms),
            reverse=True,
        )
        for signal in ordered_signals:
            key = signal_key(signal)
            if key in self.seen_signal_keys:
                suppressed += 1
                continue
            self.seen_signal_keys.add(key)
            tier = self.config.notifications.calibrated_tier.upper()
            email_queued = self._queue_email(signal, tier, timestamp_ms)
            delay = self.config.notifications.entry_delay_bars
            duplicate_pending = any(
                item.signal.symbol == signal.symbol
                and item.signal.direction is signal.direction
                for item in self.pending_signals.values()
            )
            deferred_entry = self.config.notifications.defer_to_next_open or delay > 0
            if deferred_entry and not duplicate_pending:
                target = signal.signal_time_ms + 1 + delay * BAR_MS
                self.pending_signals[key] = PendingSignal(
                    signal=signal,
                    observed_time_ms=timestamp_ms,
                    target_entry_time_ms=target,
                    expires_time_ms=target
                    + self.config.notifications.valid_for_bars * BAR_MS,
                )
                position, reason = None, "pending_entry"
            elif duplicate_pending:
                position, reason = None, "same_symbol_direction_pending"
            else:
                position, reason = self._accept_signal(
                    signal,
                    timestamp_ms,
                    candles,
                    marks,
                )
            accepted_flag = position is not None
            self._append_signal_event(
                {
                    "signal_key": key,
                    "symbol": signal.symbol,
                    "direction": signal.direction.value,
                    "signal_time_ms": signal.signal_time_ms,
                    "observed_time_ms": timestamp_ms,
                    "score": signal.score,
                    "entry_price": signal.entry_price,
                    "stop_price": signal.stop_price,
                    "take_profit_price": signal.take_profit_price,
                    "planned_loss": signal.planned_loss,
                    "tier": tier,
                    "email_eligible": self._email_eligible(tier),
                    "email_queued": email_queued,
                    "accepted": accepted_flag,
                    "reason": reason,
                }
            )
            if position is not None:
                self.positions[position.position_id] = position
                accepted += 1
            elif reason != "pending_entry":
                suppressed += 1

        self.last_run_time_ms = timestamp_ms
        self.cycle_count += 1
        self._record_equity(timestamp_ms, candles, marks)
        exposure = self.daily_loss_exposure(timestamp_ms, candles, marks)
        return {
            "timestamp_ms": timestamp_ms,
            "signals_seen": len(ordered_signals),
            "signals_accepted": accepted,
            "signals_suppressed": suppressed,
            "signals_pending": len(self.pending_signals),
            "emails_pending": sum(
                item.get("status") == "PENDING" for item in self.email_outbox
            ),
            "trades_closed": len(self.closed_trades) - closed_before,
            "funding_events_applied": funding_count,
            "open_positions": len(self.positions),
            "equity": self.account_equity(candles, marks),
            "daily_loss": exposure,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "version": 2,
            "account_equity": self.config.risk.account_equity,
            "positions": {
                key: _position_to_dict(position)
                for key, position in self.positions.items()
            },
            "closed_trades": [_trade_to_dict(trade) for trade in self.closed_trades],
            "seen_signal_keys": sorted(self.seen_signal_keys),
            "signal_events": self.signal_events,
            "pending_signals": {
                key: _pending_signal_to_dict(pending)
                for key, pending in self.pending_signals.items()
            },
            "email_outbox": self.email_outbox,
            "trade_reviews": self.trade_reviews,
            "equity_curve": self.equity_curve,
            "daily_realized_pnl": self.daily_realized_pnl,
            "current_day": self.current_day,
            "last_run_time_ms": self.last_run_time_ms,
            "cycle_count": self.cycle_count,
            "run_errors": self.run_errors,
        }

    @classmethod
    def from_dict(cls, config: AppConfig, payload: dict[str, object]) -> "ShadowLedger":
        positions_payload = payload.get("positions") or {}
        pending_payload = payload.get("pending_signals") or {}
        trades_payload = payload.get("closed_trades") or []
        return cls(
            config=config,
            positions={
                str(key): _position_from_dict(value)
                for key, value in positions_payload.items()
                if isinstance(value, dict)
            },
            closed_trades=[
                _trade_from_dict(value)
                for value in trades_payload
                if isinstance(value, dict)
            ],
            seen_signal_keys={str(value) for value in payload.get("seen_signal_keys", [])},
            signal_events=[
                value for value in payload.get("signal_events", []) if isinstance(value, dict)
            ],
            pending_signals={
                str(key): _pending_signal_from_dict(value)
                for key, value in pending_payload.items()
                if isinstance(value, dict)
            },
            email_outbox=[
                value for value in payload.get("email_outbox", []) if isinstance(value, dict)
            ],
            trade_reviews=[
                value for value in payload.get("trade_reviews", []) if isinstance(value, dict)
            ],
            equity_curve=[
                value for value in payload.get("equity_curve", []) if isinstance(value, dict)
            ],
            daily_realized_pnl={
                str(key): float(value)
                for key, value in (payload.get("daily_realized_pnl") or {}).items()
            },
            current_day=payload.get("current_day"),
            last_run_time_ms=int(payload.get("last_run_time_ms", 0)),
            cycle_count=int(payload.get("cycle_count", 0)),
            run_errors=[
                value for value in payload.get("run_errors", []) if isinstance(value, dict)
            ],
        )


class ShadowStateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self, config: AppConfig) -> ShadowLedger:
        if not self.path.exists():
            return ShadowLedger.fresh(config)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"shadow state must be a JSON object: {self.path}")
        return ShadowLedger.from_dict(config, payload)

    @contextmanager
    def lock(self, stale_after_seconds: int = 3600):
        """Prevent overlapping cron/worker processes from overwriting state."""

        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                descriptor = os.open(
                    lock_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(f"pid={os.getpid()}\n")
                break
            except FileExistsError:
                try:
                    age_seconds = max(0.0, time.time() - lock_path.stat().st_mtime)
                except FileNotFoundError:
                    continue
                if age_seconds > stale_after_seconds:
                    try:
                        lock_path.unlink()
                    except FileNotFoundError:
                        continue
                    continue
                raise RuntimeError(f"shadow state is locked by another process: {lock_path}")
        try:
            yield
        finally:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass

    def save(self, ledger: ShadowLedger) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(ledger.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if self.path.exists():
            shutil.copy2(self.path, self.path.with_suffix(self.path.suffix + ".bak"))
        temporary.replace(self.path)


def _position_to_dict(position: ShadowPosition) -> dict[str, object]:
    payload = asdict(position)
    payload["direction"] = position.direction.value
    return payload


def _position_from_dict(payload: dict[str, object]) -> ShadowPosition:
    values = dict(payload)
    values["direction"] = Direction(str(values["direction"]))
    return ShadowPosition(**values)


def _trade_to_dict(trade: BacktestTrade) -> dict[str, object]:
    payload = asdict(trade)
    payload["direction"] = trade.direction.value
    return payload


def _trade_from_dict(payload: dict[str, object]) -> BacktestTrade:
    values = dict(payload)
    values["direction"] = Direction(str(values["direction"]))
    return BacktestTrade(**values)


def _signal_to_dict(signal: SignalCandidate) -> dict[str, object]:
    payload = asdict(signal)
    payload["direction"] = signal.direction.value
    return payload


def _signal_from_dict(payload: dict[str, object]) -> SignalCandidate:
    values = dict(payload)
    values["direction"] = Direction(str(values["direction"]))
    return SignalCandidate(**values)


def _pending_signal_to_dict(pending: PendingSignal) -> dict[str, object]:
    return {
        "signal": _signal_to_dict(pending.signal),
        "observed_time_ms": pending.observed_time_ms,
        "target_entry_time_ms": pending.target_entry_time_ms,
        "expires_time_ms": pending.expires_time_ms,
    }


def _pending_signal_from_dict(payload: dict[str, object]) -> PendingSignal:
    signal = payload.get("signal")
    if not isinstance(signal, dict):
        raise ValueError("pending signal payload is missing signal")
    return PendingSignal(
        signal=_signal_from_dict(signal),
        observed_time_ms=int(payload["observed_time_ms"]),
        target_entry_time_ms=int(payload["target_entry_time_ms"]),
        expires_time_ms=int(payload["expires_time_ms"]),
    )


def _profit_factor(trades: Iterable[BacktestTrade]) -> float:
    wins = sum(max(trade.net_pnl, 0.0) for trade in trades)
    losses = sum(max(-trade.net_pnl, 0.0) for trade in trades)
    return wins / losses if losses > 0 else (math.inf if wins > 0 else 0.0)


def _week_key(timestamp_ms: int, timezone_name: str) -> str:
    from .risk import resolve_timezone

    moment = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)
    local = moment.astimezone(resolve_timezone(timezone_name))
    year, week, _ = local.isocalendar()
    return f"{year}-W{week:02d}"


def _max_drawdown(equity_curve: list[dict[str, object]], initial: float) -> float:
    values = [initial]
    values.extend(float(item["equity"]) for item in equity_curve if "equity" in item)
    peak = values[0]
    maximum = 0.0
    for value in values:
        peak = max(peak, value)
        maximum = max(maximum, (peak - value) / max(initial, 1e-12))
    return maximum


def _rolling_trade_metrics(trades: list[BacktestTrade], size: int) -> dict[str, object]:
    sample = trades[-size:]
    return {
        "requested_trades": size,
        "sample_trades": len(sample),
        "net_pnl": sum(trade.net_pnl for trade in sample),
        "profit_factor": _profit_factor(sample),
        "win_rate": sum(trade.net_pnl > 0 for trade in sample) / len(sample)
        if sample
        else 0.0,
        "average_r": sum(trade.r_multiple for trade in sample) / len(sample)
        if sample
        else 0.0,
    }


def build_forward_report(
    ledger: ShadowLedger,
    now_ms: int | None = None,
) -> dict[str, object]:
    trades = ledger.closed_trades
    initial = ledger.config.risk.account_equity
    final_equity = ledger.account_equity({}, {})
    if ledger.equity_curve:
        final_equity = float(ledger.equity_curve[-1].get("equity", final_equity))
    period_values = [
        int(item["timestamp_ms"])
        for item in ledger.equity_curve
        if "timestamp_ms" in item
    ]
    period_values.extend(trade.exit_time_ms for trade in trades)
    if ledger.last_run_time_ms:
        period_values.append(ledger.last_run_time_ms)
    period_start = min(period_values) if period_values else None
    period_end = max(period_values) if period_values else (now_ms or None)
    weekly: dict[str, int] = {}
    for trade in trades:
        key = _week_key(trade.exit_time_ms, ledger.config.risk.reset_timezone)
        weekly[key] = weekly.get(key, 0) + 1
    gross_profit = sum(max(trade.net_pnl, 0.0) for trade in trades)
    gross_loss = sum(max(-trade.net_pnl, 0.0) for trade in trades)
    outcomes: dict[str, int] = {}
    for trade in trades:
        outcomes[trade.outcome] = outcomes.get(trade.outcome, 0) + 1
    weeks_observed = len({
        _week_key(item["timestamp_ms"], ledger.config.risk.reset_timezone)
        for item in ledger.equity_curve
        if isinstance(item.get("timestamp_ms"), int)
    })
    rolling = {
        str(size): _rolling_trade_metrics(trades, size) for size in (20, 30, 50)
    }
    breaker_reasons: list[str] = []
    if len(trades) >= 30:
        recent = rolling["30"]
        if float(recent["profit_factor"]) < 1.0:
            breaker_reasons.append("rolling_30_profit_factor_below_1")
        if float(recent["average_r"]) <= 0:
            breaker_reasons.append("rolling_30_average_r_not_positive")
    if _max_drawdown(ledger.equity_curve, initial) >= 0.06:
        breaker_reasons.append("drawdown_at_or_above_6pct")
    return {
        "report": "shadow-forward-validation",
        "generated_at_ms": now_ms,
        "period": {
            "start_ms": period_start,
            "end_ms": period_end,
            "weeks_observed": weeks_observed,
        },
        "account": {
            "initial_equity": initial,
            "final_equity": final_equity,
            "net_pnl": final_equity - initial,
            "return_pct": (final_equity - initial) / max(initial, 1e-12) * 100.0,
            "max_drawdown": _max_drawdown(ledger.equity_curve, initial),
        },
        "signals": {
            "unique_seen": len(ledger.seen_signal_keys),
            "events": len(ledger.signal_events),
            "accepted": sum(1 for event in ledger.signal_events if event.get("accepted")),
            "suppressed": sum(1 for event in ledger.signal_events if not event.get("accepted")),
            "pending_entry": len(ledger.pending_signals),
        },
        "trades": {
            "closed": len(trades),
            "open": len(ledger.positions),
            "net_pnl": sum(trade.net_pnl for trade in trades),
            "raw_pnl": sum(trade.raw_pnl for trade in trades),
            "fees": sum(trade.fees for trade in trades),
            "funding_pnl": sum(trade.funding_pnl for trade in trades),
            "slippage_cost": sum(trade.slippage_cost for trade in trades),
            "win_rate": sum(1 for trade in trades if trade.net_pnl > 0) / len(trades)
            if trades
            else 0.0,
            "profit_factor": _profit_factor(trades),
            "average_r": sum(trade.r_multiple for trade in trades) / len(trades)
            if trades
            else 0.0,
            "outcomes": outcomes,
        },
        "weekly_trade_counts": weekly,
        "automatic_review": {
            "completed_reviews": len(ledger.trade_reviews),
            "rolling_trade_windows": rolling,
            "circuit_breaker": {
                "recommended_action": "PAUSE_NEW_SIGNALS"
                if breaker_reasons
                else "CONTINUE_SHADOW",
                "reasons": breaker_reasons,
            },
        },
        "email_outbox": {
            "total": len(ledger.email_outbox),
            "pending": sum(
                item.get("status") == "PENDING" for item in ledger.email_outbox
            ),
            "shadow": sum(bool(item.get("shadow")) for item in ledger.email_outbox),
        },
        "forward_checks": {
            "weekly_trade_target": "at_least_one_closed_trade_per_observed_week",
            "weeks_with_trade": len(weekly),
            "weeks_without_trade": max(weeks_observed - len(weekly), 0),
            "daily_loss_limit": ledger.config.risk.daily_loss_limit,
            "max_positions": ledger.config.risk.max_positions,
            "max_open_positions_observed": max(
                [int(item.get("open_positions", 0)) for item in ledger.equity_curve] or [0]
            ),
        },
        "state": {
            "last_run_time_ms": ledger.last_run_time_ms,
            "cycle_count": ledger.cycle_count,
            "run_errors": len(ledger.run_errors),
            "active_position_ids": sorted(ledger.positions),
            "pending_signal_ids": sorted(ledger.pending_signals),
        },
    }
