from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from .models import Candle


def resample_candles(candles: Iterable[Candle], minutes: int) -> list[Candle]:
    """Aggregate sorted lower-timeframe candles into UTC-aligned candles.

    The function deliberately does not fill gaps. A missing source candle remains
    visible to the caller instead of creating synthetic market data.
    """

    if minutes <= 0:
        raise ValueError("minutes must be positive")

    interval_ms = minutes * 60_000
    groups: dict[int, list[Candle]] = defaultdict(list)
    for candle in sorted(candles, key=lambda item: item.open_time_ms):
        bucket = (candle.open_time_ms // interval_ms) * interval_ms
        groups[bucket].append(candle)

    result: list[Candle] = []
    for bucket, group in sorted(groups.items()):
        first = group[0]
        last = group[-1]
        result.append(
            Candle(
                symbol=first.symbol,
                open_time_ms=bucket,
                close_time_ms=last.close_time_ms,
                open=first.open,
                high=max(item.high for item in group),
                low=min(item.low for item in group),
                close=last.close,
                volume=sum(item.volume for item in group),
                quote_volume=sum(item.quote_volume for item in group),
                trade_count=sum(item.trade_count for item in group),
            )
        )
    return result
