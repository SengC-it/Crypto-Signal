from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Sequence

from .config import AppConfig
from .indicators import atr, ema, previous_highs, previous_lows
from .models import Candle, Direction, SignalCandidate
from .resample import resample_candles
from .risk import risk_check


@dataclass(frozen=True)
class StrategyRun:
    signals: list[SignalCandidate]
    rejected_by_risk: int


def _is_signal_boundary(candle: Candle, interval_minutes: int) -> bool:
    if interval_minutes <= 5:
        return True
    if interval_minutes % 5 != 0:
        raise ValueError("signal_interval_minutes must be a multiple of 5")
    interval_ms = interval_minutes * 60 * 1000
    return (candle.close_time_ms + 1) % interval_ms == 0


def _last_completed_timeframe_index(
    completed_at: Sequence[int], close_time_ms: int
) -> int:
    """Return the last higher-timeframe candle completed before this close."""

    return bisect_right(completed_at, close_time_ms) - 1


def _passes_cost_filter(decision, config: AppConfig) -> bool:
    max_ratio = config.strategy.max_cost_to_price_risk_ratio
    if max_ratio <= 0:
        return True
    price_risk = max(decision.planned_loss - decision.estimated_cost, 0.0)
    if price_risk <= 0:
        return False
    return decision.estimated_cost / price_risk <= max_ratio


class MultiTimeframeBreakoutStrategy:
    """A deliberately bounded research candidate, not a claim of profitability.

    30m establishes regime, 15m confirms direction, and a closed 5m candle
    breaks the recent range. The resulting raw score must be calibrated against
    out-of-sample trades before it can be treated as a probability.
    """

    def __init__(self, config: AppConfig):
        self.config = config

    def generate(self, candles_5m: Sequence[Candle]) -> StrategyRun:
        candles = sorted(candles_5m, key=lambda item: item.open_time_ms)
        if not candles:
            return StrategyRun(signals=[], rejected_by_risk=0)
        symbol = candles[0].symbol
        if any(candle.symbol != symbol for candle in candles):
            raise ValueError("strategy input must contain one symbol")

        candles_15m = resample_candles(candles, 15)
        candles_30m = resample_candles(candles, 30)
        close_15m = [candle.close for candle in candles_15m]
        close_30m = [candle.close for candle in candles_30m]
        ema_15m = ema(close_15m, self.config.strategy.confirmation_period)
        fast_30m = ema(close_30m, self.config.strategy.trend_fast_period)
        slow_30m = ema(close_30m, self.config.strategy.trend_slow_period)
        atr_5m = atr(candles, self.config.strategy.atr_period)
        highs = previous_highs(
            [candle.high for candle in candles], self.config.strategy.entry_lookback
        )
        lows = previous_lows(
            [candle.low for candle in candles], self.config.strategy.entry_lookback
        )
        completed_at_15m = [
            candle.open_time_ms + 15 * 60 * 1000 - 1 for candle in candles_15m
        ]
        completed_at_30m = [
            candle.open_time_ms + 30 * 60 * 1000 - 1 for candle in candles_30m
        ]

        signals: list[SignalCandidate] = []
        rejected = 0
        for index, candle in enumerate(candles):
            if index == 0 or highs[index] is None or lows[index] is None:
                continue
            if not _is_signal_boundary(
                candle, self.config.strategy.signal_interval_minutes
            ):
                continue
            atr_value = atr_5m[index]
            if atr_value is None or atr_value <= 0:
                continue

            index_15m = _last_completed_timeframe_index(
                completed_at_15m, candle.close_time_ms
            )
            index_30m = _last_completed_timeframe_index(
                completed_at_30m, candle.close_time_ms
            )
            if index_15m < 0 or index_30m < 0:
                continue
            confirm_ema = ema_15m[index_15m]
            fast = fast_30m[index_30m]
            slow = slow_30m[index_30m]
            if confirm_ema is None or fast is None or slow is None:
                continue

            previous_breakout = False
            if index > self.config.strategy.entry_lookback:
                previous_breakout = (
                    candles[index - 1].close > (highs[index - 1] or float("inf"))
                    or candles[index - 1].close < (lows[index - 1] or float("-inf"))
                )
            breakout_up = candle.close > highs[index] and not previous_breakout
            breakout_down = candle.close < lows[index] and not previous_breakout

            long_trend = close_30m[index_30m] > fast > slow
            short_trend = close_30m[index_30m] < fast < slow
            long_confirm = close_15m[index_15m] > confirm_ema
            short_confirm = close_15m[index_15m] < confirm_ema

            if breakout_up and long_trend and long_confirm and candle.close > candle.open:
                direction = Direction.LONG
            elif breakout_down and short_trend and short_confirm and candle.close < candle.open:
                direction = Direction.SHORT
            else:
                continue

            stop_distance = atr_value * self.config.strategy.atr_multiplier
            if direction is Direction.LONG:
                stop_price = candle.close - stop_distance
                take_profit = candle.close + stop_distance * self.config.strategy.reward_risk
                extension = (candle.close - highs[index]) / atr_value
            else:
                stop_price = candle.close + stop_distance
                take_profit = candle.close - stop_distance * self.config.strategy.reward_risk
                extension = (lows[index] - candle.close) / atr_value

            extension_score = min(max(extension * 20.0, 0.0), 20.0)
            trend_score = 40.0
            confirmation_score = 30.0
            candle_score = 10.0
            score = min(100.0, trend_score + confirmation_score + extension_score + candle_score)
            if score < self.config.strategy.min_score:
                continue

            decision = risk_check(
                entry_price=candle.close,
                stop_price=stop_price,
                risk=self.config.risk,
                costs=self.config.costs,
                max_hold_bars=self.config.strategy.max_hold_bars,
            )
            if not decision.accepted:
                rejected += 1
                continue
            signals.append(
                SignalCandidate(
                    symbol=symbol,
                    direction=direction,
                    signal_time_ms=candle.close_time_ms,
                    entry_price=candle.close,
                    stop_price=stop_price,
                    take_profit_price=take_profit,
                    stop_distance=stop_distance,
                    score=score,
                    reason="30m trend + 15m confirmation + 5m range breakout",
                    entry_index=index,
                    max_hold_bars=self.config.strategy.max_hold_bars,
                    margin=self.config.risk.margin_per_trade,
                    leverage=decision.leverage,
                    notional=decision.notional,
                    planned_loss=decision.planned_loss,
                    estimated_cost=decision.estimated_cost,
                )
            )
        return StrategyRun(signals=signals, rejected_by_risk=rejected)


class FilteredBreakoutStrategy:
    """Breakout strategy with regime, volume, candle-quality and chase filters."""

    def __init__(self, config: AppConfig):
        self.config = config

    def generate(self, candles_5m: Sequence[Candle]) -> StrategyRun:
        candles = sorted(candles_5m, key=lambda item: item.open_time_ms)
        if not candles:
            return StrategyRun(signals=[], rejected_by_risk=0)
        symbol = candles[0].symbol
        if any(candle.symbol != symbol for candle in candles):
            raise ValueError("strategy input must contain one symbol")

        direction_mode = self.config.strategy.direction_mode
        if direction_mode not in {"both", "long", "short"}:
            raise ValueError("direction_mode must be one of: both, long, short")

        candles_15m = resample_candles(candles, 15)
        candles_30m = resample_candles(candles, 30)
        close_15m = [candle.close for candle in candles_15m]
        close_30m = [candle.close for candle in candles_30m]
        ema_15m = ema(close_15m, self.config.strategy.confirmation_period)
        fast_30m = ema(close_30m, self.config.strategy.trend_fast_period)
        slow_30m = ema(close_30m, self.config.strategy.trend_slow_period)
        atr_5m = atr(candles, self.config.strategy.atr_period)
        atr_15m = atr(candles_15m, self.config.strategy.atr_period)
        atr_30m = atr(candles_30m, self.config.strategy.atr_period)
        volume_ema = ema(
            [max(candle.volume, 0.0) for candle in candles],
            max(10, self.config.strategy.entry_lookback * 4),
        )
        highs = previous_highs(
            [candle.high for candle in candles], self.config.strategy.entry_lookback
        )
        lows = previous_lows(
            [candle.low for candle in candles], self.config.strategy.entry_lookback
        )
        completed_at_15m = [
            candle.open_time_ms + 15 * 60 * 1000 - 1 for candle in candles_15m
        ]
        completed_at_30m = [
            candle.open_time_ms + 30 * 60 * 1000 - 1 for candle in candles_30m
        ]

        signals: list[SignalCandidate] = []
        rejected = 0
        for index, candle in enumerate(candles):
            if index == 0 or highs[index] is None or lows[index] is None:
                continue
            if not _is_signal_boundary(
                candle, self.config.strategy.signal_interval_minutes
            ):
                continue
            atr_value = atr_5m[index]
            if atr_value is None or atr_value <= 0:
                continue

            index_15m = _last_completed_timeframe_index(
                completed_at_15m, candle.close_time_ms
            )
            index_30m = _last_completed_timeframe_index(
                completed_at_30m, candle.close_time_ms
            )
            if index_15m < 0 or index_30m < 0:
                continue
            confirm_ema = ema_15m[index_15m]
            fast = fast_30m[index_30m]
            slow = slow_30m[index_30m]
            if confirm_ema is None or fast is None or slow is None:
                continue

            previous_breakout = False
            if index > self.config.strategy.entry_lookback:
                previous_breakout = (
                    candles[index - 1].close > (highs[index - 1] or float("inf"))
                    or candles[index - 1].close < (lows[index - 1] or float("-inf"))
                )
            breakout_up = candle.close > highs[index] and not previous_breakout
            breakout_down = candle.close < lows[index] and not previous_breakout

            long_trend = close_30m[index_30m] > fast > slow
            short_trend = close_30m[index_30m] < fast < slow
            long_confirm = close_15m[index_15m] > confirm_ema
            short_confirm = close_15m[index_15m] < confirm_ema

            if breakout_up and long_trend and long_confirm and candle.close > candle.open:
                direction = Direction.LONG
            elif breakout_down and short_trend and short_confirm and candle.close < candle.open:
                direction = Direction.SHORT
            else:
                continue
            if direction_mode != "both" and direction.value.lower() != direction_mode:
                continue

            trend_atr = atr_30m[index_30m]
            confirm_atr = atr_15m[index_15m]
            trend_gap_atr = (
                abs(fast - slow) / trend_atr if trend_atr and trend_atr > 0 else 0.0
            )
            confirm_gap_atr = (
                abs(close_15m[index_15m] - confirm_ema) / confirm_atr
                if confirm_atr and confirm_atr > 0
                else 0.0
            )
            volume_base = volume_ema[index]
            volume_ratio = candle.volume / volume_base if volume_base and volume_base > 0 else 0.0
            body_atr = abs(candle.close - candle.open) / atr_value

            if trend_gap_atr < self.config.strategy.min_trend_gap_atr:
                continue
            if volume_ratio < self.config.strategy.min_volume_ratio:
                continue
            if body_atr < self.config.strategy.min_body_atr:
                continue
            if (
                self.config.strategy.min_quote_volume > 0
                and candle.quote_volume < self.config.strategy.min_quote_volume
            ):
                continue

            if direction is Direction.LONG:
                extension = (candle.close - highs[index]) / atr_value
            else:
                extension = (lows[index] - candle.close) / atr_value
            if extension < 0:
                continue
            if (
                self.config.strategy.max_breakout_atr > 0
                and extension > self.config.strategy.max_breakout_atr
            ):
                continue

            stop_distance = atr_value * self.config.strategy.atr_multiplier
            if direction is Direction.LONG:
                stop_price = candle.close - stop_distance
                take_profit = candle.close + stop_distance * self.config.strategy.reward_risk
            else:
                stop_price = candle.close + stop_distance
                take_profit = candle.close - stop_distance * self.config.strategy.reward_risk

            trend_score = min(40.0, 20.0 + trend_gap_atr * 10.0)
            confirmation_score = min(30.0, 15.0 + confirm_gap_atr * 10.0)
            breakout_score = min(20.0, extension * 10.0)
            quality_score = min(10.0, body_atr * 5.0 + max(volume_ratio - 1.0, 0.0) * 5.0)
            score = min(100.0, trend_score + confirmation_score + breakout_score + quality_score)
            if score < self.config.strategy.min_score:
                continue

            decision = risk_check(
                entry_price=candle.close,
                stop_price=stop_price,
                risk=self.config.risk,
                costs=self.config.costs,
                max_hold_bars=self.config.strategy.max_hold_bars,
            )
            if not decision.accepted:
                rejected += 1
                continue
            if not _passes_cost_filter(decision, self.config):
                continue
            signals.append(
                SignalCandidate(
                    symbol=symbol,
                    direction=direction,
                    signal_time_ms=candle.close_time_ms,
                    entry_price=candle.close,
                    stop_price=stop_price,
                    take_profit_price=take_profit,
                    stop_distance=stop_distance,
                    score=score,
                    reason=(
                        "30m regime + 15m confirmation + 5m breakout + "
                        "volume/body quality filter"
                    ),
                    entry_index=index,
                    max_hold_bars=self.config.strategy.max_hold_bars,
                    margin=self.config.risk.margin_per_trade,
                    leverage=decision.leverage,
                    notional=decision.notional,
                    planned_loss=decision.planned_loss,
                    estimated_cost=decision.estimated_cost,
                )
            )
        return StrategyRun(signals=signals, rejected_by_risk=rejected)


class TrendPullbackStrategy:
    """Trend-following pullback and reclaim strategy.

    The 30m chart defines the regime, a completed 15m candle confirms it, and
    a closed 5m candle must reclaim the 5m EMA after a recent pullback. The
    max_breakout_atr setting is reused as the maximum distance from the EMA at
    entry so the strategy does not chase an already-extended move.
    """

    def __init__(self, config: AppConfig):
        self.config = config

    def generate(self, candles_5m: Sequence[Candle]) -> StrategyRun:
        candles = sorted(candles_5m, key=lambda item: item.open_time_ms)
        if not candles:
            return StrategyRun(signals=[], rejected_by_risk=0)
        symbol = candles[0].symbol
        if any(candle.symbol != symbol for candle in candles):
            raise ValueError("strategy input must contain one symbol")

        direction_mode = self.config.strategy.direction_mode
        if direction_mode not in {"both", "long", "short"}:
            raise ValueError("direction_mode must be one of: both, long, short")

        candles_15m = resample_candles(candles, 15)
        candles_30m = resample_candles(candles, 30)
        close_5m = [candle.close for candle in candles]
        close_15m = [candle.close for candle in candles_15m]
        close_30m = [candle.close for candle in candles_30m]
        ema_5m = ema(close_5m, max(10, self.config.strategy.confirmation_period // 2))
        ema_15m = ema(close_15m, self.config.strategy.confirmation_period)
        fast_30m = ema(close_30m, self.config.strategy.trend_fast_period)
        slow_30m = ema(close_30m, self.config.strategy.trend_slow_period)
        atr_5m = atr(candles, self.config.strategy.atr_period)
        atr_15m = atr(candles_15m, self.config.strategy.atr_period)
        atr_30m = atr(candles_30m, self.config.strategy.atr_period)
        volume_ema = ema(
            [max(candle.volume, 0.0) for candle in candles],
            max(10, self.config.strategy.entry_lookback * 4),
        )
        completed_at_15m = [
            candle.open_time_ms + 15 * 60 * 1000 - 1 for candle in candles_15m
        ]
        completed_at_30m = [
            candle.open_time_ms + 30 * 60 * 1000 - 1 for candle in candles_30m
        ]

        signals: list[SignalCandidate] = []
        rejected = 0
        for index, candle in enumerate(candles):
            if index == 0 or not _is_signal_boundary(
                candle, self.config.strategy.signal_interval_minutes
            ):
                continue
            atr_value = atr_5m[index]
            ema_value = ema_5m[index]
            if atr_value is None or atr_value <= 0 or ema_value is None:
                continue

            index_15m = _last_completed_timeframe_index(completed_at_15m, candle.close_time_ms)
            index_30m = _last_completed_timeframe_index(completed_at_30m, candle.close_time_ms)
            if index_15m < 0 or index_30m < 0:
                continue
            confirm_ema = ema_15m[index_15m]
            fast = fast_30m[index_30m]
            slow = slow_30m[index_30m]
            confirm_atr = atr_15m[index_15m]
            trend_atr = atr_30m[index_30m]
            if (
                confirm_ema is None
                or fast is None
                or slow is None
                or confirm_atr is None
                or confirm_atr <= 0
                or trend_atr is None
                or trend_atr <= 0
            ):
                continue

            long_trend = close_30m[index_30m] > fast > slow
            short_trend = close_30m[index_30m] < fast < slow
            long_confirm = close_15m[index_15m] > confirm_ema
            short_confirm = close_15m[index_15m] < confirm_ema
            trend_gap_atr = abs(fast - slow) / trend_atr
            confirm_gap_atr = abs(close_15m[index_15m] - confirm_ema) / confirm_atr
            volume_base = volume_ema[index]
            volume_ratio = (
                candle.volume / volume_base
                if volume_base is not None and volume_base > 0
                else 0.0
            )
            body_atr = abs(candle.close - candle.open) / atr_value
            if trend_gap_atr < self.config.strategy.min_trend_gap_atr:
                continue
            if volume_ratio < self.config.strategy.min_volume_ratio:
                continue
            if body_atr < self.config.strategy.min_body_atr:
                continue
            if (
                self.config.strategy.min_quote_volume > 0
                and candle.quote_volume < self.config.strategy.min_quote_volume
            ):
                continue

            recent_start = max(0, index - self.config.strategy.entry_lookback)
            recent = candles[recent_start:index]
            if not recent:
                continue
            previous = candles[index - 1]
            tolerance = self.config.strategy.pullback_tolerance_atr * atr_value

            long_pullback = any(item.low <= ema_value + tolerance for item in recent)
            short_pullback = any(item.high >= ema_value - tolerance for item in recent)
            long_reclaim = (
                long_pullback
                and candle.close > candle.open
                and candle.close > ema_value
                and candle.close > previous.high
            )
            short_reclaim = (
                short_pullback
                and candle.close < candle.open
                and candle.close < ema_value
                and candle.close < previous.low
            )

            if long_reclaim and long_trend and long_confirm:
                direction = Direction.LONG
                reentry_distance = (candle.close - ema_value) / atr_value
            elif short_reclaim and short_trend and short_confirm:
                direction = Direction.SHORT
                reentry_distance = (ema_value - candle.close) / atr_value
            else:
                continue
            if direction_mode != "both" and direction.value.lower() != direction_mode:
                continue
            if reentry_distance < 0:
                continue
            if (
                self.config.strategy.max_breakout_atr > 0
                and reentry_distance > self.config.strategy.max_breakout_atr
            ):
                continue

            stop_distance = atr_value * self.config.strategy.atr_multiplier
            if direction is Direction.LONG:
                stop_price = candle.close - stop_distance
                take_profit = candle.close + stop_distance * self.config.strategy.reward_risk
            else:
                stop_price = candle.close + stop_distance
                take_profit = candle.close - stop_distance * self.config.strategy.reward_risk

            trend_score = min(40.0, 20.0 + trend_gap_atr * 10.0)
            confirmation_score = min(30.0, 15.0 + confirm_gap_atr * 10.0)
            pullback_score = min(
                20.0,
                10.0 + body_atr * 8.0 + max(0.0, 1.0 - reentry_distance) * 4.0,
            )
            quality_score = min(
                10.0,
                max(volume_ratio - 1.0, 0.0) * 5.0 + min(body_atr, 1.0) * 5.0,
            )
            score = min(100.0, trend_score + confirmation_score + pullback_score + quality_score)
            if score < self.config.strategy.min_score:
                continue

            decision = risk_check(
                entry_price=candle.close,
                stop_price=stop_price,
                risk=self.config.risk,
                costs=self.config.costs,
                max_hold_bars=self.config.strategy.max_hold_bars,
            )
            if not decision.accepted:
                rejected += 1
                continue
            if not _passes_cost_filter(decision, self.config):
                continue
            signals.append(
                SignalCandidate(
                    symbol=symbol,
                    direction=direction,
                    signal_time_ms=candle.close_time_ms,
                    entry_price=candle.close,
                    stop_price=stop_price,
                    take_profit_price=take_profit,
                    stop_distance=stop_distance,
                    score=score,
                    reason="30m trend + completed 15m confirmation + 5m EMA pullback reclaim",
                    entry_index=index,
                    max_hold_bars=self.config.strategy.max_hold_bars,
                    margin=self.config.risk.margin_per_trade,
                    leverage=decision.leverage,
                    notional=decision.notional,
                    planned_loss=decision.planned_loss,
                    estimated_cost=decision.estimated_cost,
                )
            )
        return StrategyRun(signals=signals, rejected_by_risk=rejected)


def build_strategy(config: AppConfig):
    if config.strategy.mode == "baseline":
        return MultiTimeframeBreakoutStrategy(config)
    if config.strategy.mode == "filtered_breakout":
        return FilteredBreakoutStrategy(config)
    if config.strategy.mode == "trend_pullback":
        return TrendPullbackStrategy(config)
    raise ValueError(f"unsupported strategy mode: {config.strategy.mode}")
