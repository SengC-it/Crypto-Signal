from __future__ import annotations

from bisect import bisect_right
from typing import Sequence

from .models import Direction, FundingRate
from .risk import funding_pnl


class FundingSeries:
    def __init__(self, rates: Sequence[FundingRate]):
        self._rates = sorted(rates, key=lambda item: item.funding_time_ms)
        self._times = [item.funding_time_ms for item in self._rates]

    def pnl_between(
        self,
        direction: Direction,
        notional: float,
        start_time_ms: int,
        end_time_ms: int,
    ) -> float:
        start = bisect_right(self._times, start_time_ms)
        end = bisect_right(self._times, end_time_ms)
        return sum(
            funding_pnl(direction, notional, item.rate)
            for item in self._rates[start:end]
        )

    def rate_at_or_before(self, timestamp_ms: int) -> float | None:
        """Return the latest known funding rate at a signal timestamp."""

        index = bisect_right(self._times, timestamp_ms) - 1
        if index < 0:
            return None
        return self._rates[index].rate

    def filter_signals(self, signals, max_abs_rate: float):
        if max_abs_rate <= 0:
            return list(signals)
        filtered = []
        for signal in signals:
            rate = self.rate_at_or_before(signal.signal_time_ms)
            if rate is not None and abs(rate) <= max_abs_rate:
                filtered.append(signal)
        return filtered
