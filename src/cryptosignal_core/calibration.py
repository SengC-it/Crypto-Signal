from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from .models import BacktestTrade


@dataclass(frozen=True)
class ScoreBucket:
    lower_bound: float
    upper_bound: float
    samples: int
    win_probability: Optional[float]
    expectancy_r: Optional[float]
    tier: str


class ScoreCalibrator:
    """Calibrate raw rule scores using a separate research sample.

    The default thresholds are research placeholders. They must be fitted on
    the training/validation window and frozen before the final test window.
    """

    def __init__(
        self,
        min_samples: int = 30,
        min_a_probability: float = 0.55,
        min_a_expectancy_r: float = 0.10,
    ):
        self.min_samples = min_samples
        self.min_a_probability = min_a_probability
        self.min_a_expectancy_r = min_a_expectancy_r
        self.buckets: list[ScoreBucket] = []

    def fit(self, trades: Iterable[BacktestTrade]) -> list[ScoreBucket]:
        groups: dict[int, list[BacktestTrade]] = {}
        for trade in trades:
            bucket = min(int(trade.score // 10) * 10, 90)
            groups.setdefault(bucket, []).append(trade)

        result: list[ScoreBucket] = []
        for lower in sorted(groups):
            records = groups[lower]
            samples = len(records)
            win_probability = sum(trade.net_pnl > 0 for trade in records) / samples
            expectancy_r = sum(trade.r_multiple for trade in records) / samples
            if (
                samples >= self.min_samples
                and win_probability >= self.min_a_probability
                and expectancy_r >= self.min_a_expectancy_r
            ):
                tier = "A"
            elif samples >= self.min_samples and expectancy_r > 0:
                tier = "B"
            else:
                tier = "C"
            result.append(
                ScoreBucket(
                    lower_bound=float(lower),
                    upper_bound=float(lower + 10),
                    samples=samples,
                    win_probability=win_probability,
                    expectancy_r=expectancy_r,
                    tier=tier,
                )
            )
        self.buckets = result
        return result

    def lookup(self, score: float) -> Optional[ScoreBucket]:
        for bucket in self.buckets:
            if bucket.lower_bound <= score < bucket.upper_bound:
                return bucket
        return None

    def probability(self, score: float) -> Optional[float]:
        bucket = self.lookup(score)
        return bucket.win_probability if bucket else None


@dataclass(frozen=True)
class TemporalTradeSplit:
    train: tuple[BacktestTrade, ...]
    validation: tuple[BacktestTrade, ...]
    test: tuple[BacktestTrade, ...]


def temporal_split(
    trades: Iterable[BacktestTrade],
    train_ratio: float = 0.6,
    validation_ratio: float = 0.2,
) -> TemporalTradeSplit:
    if train_ratio <= 0 or validation_ratio < 0 or train_ratio + validation_ratio >= 1:
        raise ValueError("train_ratio and validation_ratio must leave a test window")
    ordered = tuple(sorted(trades, key=lambda trade: trade.entry_time_ms))
    train_end = max(1, int(len(ordered) * train_ratio)) if ordered else 0
    validation_end = int(len(ordered) * (train_ratio + validation_ratio))
    validation_end = max(train_end, min(len(ordered), validation_end))
    return TemporalTradeSplit(
        train=ordered[:train_end],
        validation=ordered[train_end:validation_end],
        test=ordered[validation_end:],
    )


def classify_tiers(
    trades: Iterable[BacktestTrade],
    calibrator: ScoreCalibrator,
) -> dict[str, list[BacktestTrade]]:
    grouped: dict[str, list[BacktestTrade]] = {"A": [], "B": [], "C": []}
    for trade in trades:
        bucket = calibrator.lookup(trade.score)
        tier = bucket.tier if bucket else "C"
        grouped.setdefault(tier, []).append(trade)
    return grouped
