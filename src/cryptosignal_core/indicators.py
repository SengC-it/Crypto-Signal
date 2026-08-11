from __future__ import annotations

from typing import Optional, Sequence

from .models import Candle


def ema(values: Sequence[float], period: int) -> list[Optional[float]]:
    if period <= 0:
        raise ValueError("period must be positive")
    result: list[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return result

    seed = sum(values[:period]) / period
    result[period - 1] = seed
    multiplier = 2.0 / (period + 1.0)
    previous = seed
    for index in range(period, len(values)):
        previous = (values[index] - previous) * multiplier + previous
        result[index] = previous
    return result


def true_ranges(candles: Sequence[Candle]) -> list[float]:
    result: list[float] = []
    previous_close: Optional[float] = None
    for candle in candles:
        if previous_close is None:
            result.append(candle.high - candle.low)
        else:
            result.append(
                max(
                    candle.high - candle.low,
                    abs(candle.high - previous_close),
                    abs(candle.low - previous_close),
                )
            )
        previous_close = candle.close
    return result


def atr(candles: Sequence[Candle], period: int) -> list[Optional[float]]:
    ranges = true_ranges(candles)
    return ema(ranges, period)


def previous_highs(values: Sequence[float], lookback: int) -> list[Optional[float]]:
    if lookback <= 0:
        raise ValueError("lookback must be positive")
    result: list[Optional[float]] = [None] * len(values)
    for index in range(lookback, len(values)):
        result[index] = max(values[index - lookback : index])
    return result


def previous_lows(values: Sequence[float], lookback: int) -> list[Optional[float]]:
    if lookback <= 0:
        raise ValueError("lookback must be positive")
    result: list[Optional[float]] = [None] * len(values)
    for index in range(lookback, len(values)):
        result[index] = min(values[index - lookback : index])
    return result
