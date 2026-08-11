from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from .config import CostConfig, RiskConfig
from .models import Direction


@dataclass(frozen=True)
class RiskDecision:
    accepted: bool
    notional: float
    planned_loss: float
    reason: str
    estimated_cost: float = 0.0
    leverage: float = 0.0


def round_trip_cost(
    notional: float,
    costs: CostConfig,
    estimated_hold_hours: float,
) -> float:
    fee_cost = notional * costs.taker_fee_rate * 2.0
    slippage_cost = notional * costs.slippage_rate * 2.0
    funding_cost = notional * abs(costs.funding_buffer_rate_per_8h) * max(estimated_hold_hours, 0.0) / 8.0
    return fee_cost + slippage_cost + funding_cost


def planned_loss(
    entry_price: float,
    stop_price: float,
    margin: float,
    leverage: float,
    costs: CostConfig,
    max_hold_bars: int,
    bar_minutes: int = 5,
) -> tuple[float, float]:
    if entry_price <= 0 or stop_price <= 0:
        raise ValueError("entry and stop prices must be positive")
    if margin <= 0 or leverage <= 0:
        raise ValueError("margin and leverage must be positive")
    notional = margin * leverage
    price_loss = abs(entry_price - stop_price) / entry_price * notional
    hold_hours = max_hold_bars * bar_minutes / 60.0
    return price_loss + round_trip_cost(notional, costs, hold_hours), notional


def risk_check(
    entry_price: float,
    stop_price: float,
    risk: RiskConfig,
    costs: CostConfig,
    max_hold_bars: int,
) -> RiskDecision:
    price_loss_ratio = abs(entry_price - stop_price) / entry_price
    hold_hours = max(max_hold_bars, 0) * 5 / 60.0
    per_notional_cost = (
        2.0 * costs.taker_fee_rate
        + 2.0 * costs.slippage_rate
        + abs(costs.funding_buffer_rate_per_8h) * hold_hours / 8.0
    )
    effective_leverage = risk.max_leverage
    if risk.dynamic_leverage:
        risk_ratio = price_loss_ratio + per_notional_cost
        leverage_by_loss = (
            risk.max_trade_loss / (risk.margin_per_trade * risk_ratio)
            if risk_ratio > 0
            else risk.max_leverage
        )
        liquidation_ratio = price_loss_ratio + max(risk.liquidation_buffer_ratio, 0.0)
        leverage_by_liquidation = (
            1.0 / liquidation_ratio if liquidation_ratio > 0 else risk.max_leverage
        )
        effective_leverage = min(
            risk.max_leverage,
            leverage_by_loss,
            leverage_by_liquidation,
        )
        if effective_leverage < risk.min_effective_leverage:
            return RiskDecision(
                accepted=False,
                notional=max(risk.margin_per_trade * effective_leverage, 0.0),
                planned_loss=risk.max_trade_loss,
                reason=(
                    f"effective leverage {effective_leverage:.2f} below minimum "
                    f"{risk.min_effective_leverage:.2f}; signal suppressed"
                ),
                estimated_cost=0.0,
                leverage=max(effective_leverage, 0.0),
            )
    loss, notional = planned_loss(
        entry_price=entry_price,
        stop_price=stop_price,
        margin=risk.margin_per_trade,
        leverage=effective_leverage,
        costs=costs,
        max_hold_bars=max_hold_bars,
    )
    price_loss = price_loss_ratio * notional
    estimated_cost = max(loss - price_loss, 0.0)
    if loss > risk.max_trade_loss:
        return RiskDecision(
            accepted=False,
            notional=notional,
            planned_loss=loss,
            reason=(
                f"planned loss {loss:.2f} exceeds max trade loss "
                f"{risk.max_trade_loss:.2f}; signal suppressed"
            ),
            estimated_cost=estimated_cost,
            leverage=effective_leverage,
        )
    return RiskDecision(
        accepted=True,
        notional=notional,
        planned_loss=loss,
        reason="accepted",
        estimated_cost=estimated_cost,
        leverage=effective_leverage,
    )


@lru_cache(maxsize=8)
def resolve_timezone(timezone_name: str):
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        if timezone_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        elif timezone_name == "UTC":
            return timezone.utc
        else:
            raise


def day_key(timestamp_ms: int, timezone_name: str = "Asia/Shanghai") -> str:
    moment = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)
    zone = resolve_timezone(timezone_name)
    return moment.astimezone(zone).date().isoformat()


def directional_pnl(direction: Direction, entry_price: float, mark_price: float, quantity: float) -> float:
    return (mark_price - entry_price) * quantity * direction.sign


def funding_pnl(direction: Direction, notional: float, funding_rate: float) -> float:
    """Positive funding means longs pay and shorts receive."""

    return -direction.sign * notional * funding_rate


def adverse_entry_price(direction: Direction, price: float, slippage_rate: float) -> float:
    return price * (1.0 + slippage_rate * direction.sign)


def adverse_exit_price(direction: Direction, price: float, slippage_rate: float) -> float:
    return price * (1.0 - slippage_rate * direction.sign)
