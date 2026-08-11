from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"

    @property
    def sign(self) -> int:
        return 1 if self is Direction.LONG else -1


@dataclass(frozen=True)
class Candle:
    symbol: str
    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    quote_volume: float = 0.0
    trade_count: int = 0


@dataclass(frozen=True)
class FundingRate:
    symbol: str
    funding_time_ms: int
    rate: float


@dataclass(frozen=True)
class SignalCandidate:
    symbol: str
    direction: Direction
    signal_time_ms: int
    entry_price: float
    stop_price: float
    take_profit_price: float
    stop_distance: float
    score: float
    reason: str
    entry_index: int
    max_hold_bars: int
    margin: float
    leverage: float
    notional: float
    planned_loss: float
    estimated_win_probability: Optional[float] = None
    estimated_cost: float = 0.0


@dataclass(frozen=True)
class BacktestTrade:
    symbol: str
    direction: Direction
    signal_time_ms: int
    entry_time_ms: int
    exit_time_ms: int
    entry_price: float
    exit_price: float
    stop_price: float
    take_profit_price: float
    outcome: str
    raw_pnl: float
    fees: float
    funding_pnl: float
    slippage_cost: float
    net_pnl: float
    risk_unit: float
    score: float
    estimated_cost: float = 0.0
    bars_held: int = 0
    mfe_r: float = 0.0
    mae_r: float = 0.0

    @property
    def r_multiple(self) -> float:
        if self.risk_unit == 0:
            return 0.0
        return self.net_pnl / self.risk_unit
