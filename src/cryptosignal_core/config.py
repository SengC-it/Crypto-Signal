from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class RiskConfig:
    account_equity: float = 10_000.0
    margin_per_trade: float = 100.0
    max_leverage: float = 20.0
    max_positions: int = 6
    max_trade_loss: float = 100.0
    daily_loss_limit: float = 600.0
    reset_timezone: str = "Asia/Shanghai"
    dynamic_leverage: bool = False
    min_effective_leverage: float = 1.0
    liquidation_buffer_ratio: float = 0.01


@dataclass(frozen=True)
class CostConfig:
    taker_fee_rate: float = 0.0005
    slippage_rate: float = 0.0005
    funding_buffer_rate_per_8h: float = 0.0003


@dataclass(frozen=True)
class StrategyConfig:
    mode: str = "baseline"
    signal_interval_minutes: int = 5
    entry_lookback: int = 3
    trend_fast_period: int = 20
    trend_slow_period: int = 50
    confirmation_period: int = 20
    atr_period: int = 14
    atr_multiplier: float = 1.5
    reward_risk: float = 2.0
    max_hold_bars: int = 36
    min_score: float = 60.0
    min_trend_gap_atr: float = 0.0
    min_volume_ratio: float = 0.0
    min_body_atr: float = 0.0
    max_breakout_atr: float = 2.0
    pullback_tolerance_atr: float = 0.5
    direction_mode: str = "both"
    max_cost_to_price_risk_ratio: float = 1.0
    break_even_trigger_r: float = 0.0
    break_even_offset_r: float = 0.0
    partial_take_profit_r: float = 0.0
    partial_take_profit_fraction: float = 0.0
    trailing_activation_r: float = 0.0
    trailing_distance_r: float = 0.0
    min_quote_volume: float = 0.0
    max_abs_funding_rate: float = 0.0


@dataclass(frozen=True)
class NotificationConfig:
    mode: str = "disabled"
    sender_display_name: str = "Crypto Signal"
    strategy_version: str = "unversioned"
    calibrated_tier: str = "UNCALIBRATED"
    min_email_tier: str = "A"
    queue_shadow_b: bool = False
    defer_to_next_open: bool = False
    entry_delay_bars: int = 0
    max_entry_deviation_atr: float = 0.0
    valid_for_bars: int = 2


@dataclass(frozen=True)
class AppConfig:
    risk: RiskConfig = RiskConfig()
    costs: CostConfig = CostConfig()
    strategy: StrategyConfig = StrategyConfig()
    notifications: NotificationConfig = NotificationConfig()


def load_config(path: str | Path) -> AppConfig:
    """Load a small TOML config without introducing a runtime dependency."""

    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    risk = RiskConfig(**raw.get("risk", {}))
    costs = CostConfig(**raw.get("costs", {}))
    strategy = StrategyConfig(**raw.get("strategy", {}))
    notifications = NotificationConfig(**raw.get("notifications", {}))
    if notifications.entry_delay_bars < 0:
        raise ValueError("notifications.entry_delay_bars must be non-negative")
    if notifications.valid_for_bars < 1:
        raise ValueError("notifications.valid_for_bars must be positive")
    return AppConfig(
        risk=risk,
        costs=costs,
        strategy=strategy,
        notifications=notifications,
    )
