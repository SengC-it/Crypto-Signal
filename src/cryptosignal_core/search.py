from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from random import Random
from typing import Iterable

from .backtest import BacktestEngine
from .config import AppConfig
from .data import load_funding_csv, load_kline_series
from .funding import FundingSeries
from .models import BacktestTrade
from .strategy import build_strategy


SEARCH_AXES: dict[str, tuple[float | int | str, ...]] = {
    "signal_interval_minutes": (5, 15, 30),
    "entry_lookback": (2, 3, 6, 12),
    "atr_multiplier": (1.0, 1.25, 1.5, 2.0),
    "reward_risk": (1.0, 1.5, 2.0, 2.5, 3.0),
    "max_hold_bars": (12, 24, 36, 48, 72),
    "min_score": (80.0, 90.0, 95.0),
    "min_trend_gap_atr": (0.0, 0.15, 0.25, 0.4),
    "min_volume_ratio": (0.0, 1.0, 1.2, 1.5),
    "min_body_atr": (0.0, 0.1, 0.2, 0.3),
    "max_breakout_atr": (0.75, 1.0, 1.5, 2.0),
    "direction_mode": ("both", "long", "short"),
    "max_cost_to_price_risk_ratio": (1.0, 0.5, 0.25),
}


@dataclass(frozen=True)
class StrategyVariant:
    name: str
    overrides: tuple[tuple[str, float | int | str], ...]

    def apply(self, config: AppConfig) -> AppConfig:
        values = dict(self.overrides)
        return replace(config, strategy=replace(config.strategy, **values))

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, **dict(self.overrides)}


def _variant_name(
    values: dict[str, float | int | str], baseline: bool = False
) -> str:
    prefix = "baseline" if baseline else "variant"
    return (
        f"{prefix}-int{values['signal_interval_minutes']}-lb{values['entry_lookback']}"
        f"-atr{values['atr_multiplier']}"
        f"-rr{values['reward_risk']}-hold{values['max_hold_bars']}"
        f"-score{values['min_score']}-gap{values['min_trend_gap_atr']}"
        f"-vol{values['min_volume_ratio']}-body{values['min_body_atr']}"
        f"-max{values['max_breakout_atr']}-dir{values['direction_mode']}"
        f"-cost{values['max_cost_to_price_risk_ratio']}"
    )


def build_variants(
    config: AppConfig,
    max_variants: int = 24,
    seed: int = 42,
) -> list[StrategyVariant]:
    if max_variants <= 0:
        raise ValueError("max_variants must be positive")
    baseline_values = {
        name: getattr(config.strategy, name) for name in SEARCH_AXES
    }
    variants: list[StrategyVariant] = [
        StrategyVariant(
            name=_variant_name(baseline_values, baseline=True),
            overrides=tuple(baseline_values.items()),
        )
    ]
    anchor_updates = [
        {
            "signal_interval_minutes": 5,
            "entry_lookback": 6,
            "atr_multiplier": 2.0,
            "reward_risk": 2.0,
            "max_hold_bars": 72,
            "min_score": 80.0,
            "min_trend_gap_atr": 0.4,
            "min_volume_ratio": 1.5,
            "min_body_atr": 0.1,
            "max_breakout_atr": 2.0,
            "direction_mode": "long",
            "max_cost_to_price_risk_ratio": 1.0,
        },
        {
            "signal_interval_minutes": 15,
            "entry_lookback": 6,
            "atr_multiplier": 2.0,
            "reward_risk": 2.0,
            "max_hold_bars": 72,
            "min_score": 80.0,
            "min_trend_gap_atr": 0.4,
            "min_volume_ratio": 1.5,
            "min_body_atr": 0.1,
            "max_breakout_atr": 2.0,
            "direction_mode": "long",
            "max_cost_to_price_risk_ratio": 1.0,
        },
        {
            "signal_interval_minutes": 15,
            "entry_lookback": 6,
            "atr_multiplier": 2.0,
            "reward_risk": 2.0,
            "max_hold_bars": 72,
            "min_score": 80.0,
            "min_trend_gap_atr": 0.4,
            "min_volume_ratio": 1.5,
            "min_body_atr": 0.1,
            "max_breakout_atr": 2.0,
            "direction_mode": "long",
            "max_cost_to_price_risk_ratio": 0.5,
        },
        {
            "signal_interval_minutes": 30,
            "entry_lookback": 6,
            "atr_multiplier": 2.0,
            "reward_risk": 2.0,
            "max_hold_bars": 72,
            "min_score": 80.0,
            "min_trend_gap_atr": 0.4,
            "min_volume_ratio": 1.5,
            "min_body_atr": 0.1,
            "max_breakout_atr": 2.0,
            "direction_mode": "long",
            "max_cost_to_price_risk_ratio": 1.0,
        },
        {
            "signal_interval_minutes": 15,
            "entry_lookback": 6,
            "atr_multiplier": 2.0,
            "reward_risk": 2.0,
            "max_hold_bars": 72,
            "min_score": 80.0,
            "min_trend_gap_atr": 0.4,
            "min_volume_ratio": 1.5,
            "min_body_atr": 0.1,
            "max_breakout_atr": 2.0,
            "direction_mode": "both",
            "max_cost_to_price_risk_ratio": 1.0,
        },
    ]
    seen_values = {tuple(baseline_values.items())}
    for updates in anchor_updates:
        values = dict(baseline_values)
        values.update(updates)
        frozen = tuple(values.items())
        if frozen in seen_values or len(variants) >= max_variants:
            continue
        seen_values.add(frozen)
        variants.append(
            StrategyVariant(
                name=_variant_name(values),
                overrides=frozen,
            )
        )
    rng = Random(seed)
    while len(variants) < max_variants:
        values = {
            name: rng.choice(axis_values)
            for name, axis_values in SEARCH_AXES.items()
        }
        frozen = tuple(values.items())
        if frozen in seen_values:
            continue
        seen_values.add(frozen)
        variants.append(
            StrategyVariant(
                name=_variant_name(values),
                overrides=frozen,
            )
        )
    return variants


@dataclass(frozen=True)
class SearchJob:
    symbol: str
    klines_root: str
    mark_root: str | None
    funding_root: str | None
    interval: str
    start_period: str | None
    end_period: str | None
    train_end_ms: int
    validation_end_ms: int
    config: AppConfig
    variants: tuple[StrategyVariant, ...]


def _empty_metrics() -> dict[str, float | int]:
    return {
        "samples": 0,
        "wins": 0,
        "net_pnl": 0.0,
        "raw_pnl": 0.0,
        "fees": 0.0,
        "funding_pnl": 0.0,
        "slippage_cost": 0.0,
        "r_sum": 0.0,
        "gross_profit": 0.0,
        "gross_loss": 0.0,
    }


def _add_trade(metrics: dict[str, float | int], trade: BacktestTrade) -> None:
    metrics["samples"] += 1
    metrics["wins"] += int(trade.net_pnl > 0)
    metrics["net_pnl"] += trade.net_pnl
    metrics["raw_pnl"] += trade.raw_pnl
    metrics["fees"] += trade.fees
    metrics["funding_pnl"] += trade.funding_pnl
    metrics["slippage_cost"] += trade.slippage_cost
    metrics["r_sum"] += trade.r_multiple
    metrics["gross_profit"] += max(trade.net_pnl, 0.0)
    metrics["gross_loss"] += max(-trade.net_pnl, 0.0)


def _finalize_metrics(metrics: dict[str, float | int]) -> dict[str, float | int]:
    samples = int(metrics["samples"])
    gross_loss = float(metrics["gross_loss"])
    return {
        "samples": samples,
        "wins": int(metrics["wins"]),
        "win_probability": int(metrics["wins"]) / samples if samples else 0.0,
        "expectancy_r": float(metrics["r_sum"]) / samples if samples else 0.0,
        "net_pnl": float(metrics["net_pnl"]),
        "raw_pnl": float(metrics["raw_pnl"]),
        "fees": float(metrics["fees"]),
        "funding_pnl": float(metrics["funding_pnl"]),
        "slippage_cost": float(metrics["slippage_cost"]),
        "gross_profit": float(metrics["gross_profit"]),
        "gross_loss": gross_loss,
        "profit_factor": (
            float(metrics["gross_profit"]) / gross_loss
            if gross_loss
            else (float("inf") if metrics["gross_profit"] else 0.0)
        ),
    }


def _bucket_for_trade(trade: BacktestTrade, job: SearchJob) -> str:
    if trade.entry_time_ms < job.train_end_ms:
        return "train"
    if trade.entry_time_ms < job.validation_end_ms:
        return "validation"
    return "test"


def evaluate_symbol(job: SearchJob) -> dict[str, object]:
    candles = load_kline_series(
        job.klines_root,
        job.symbol,
        job.interval,
        job.start_period,
        job.end_period,
    )
    mark_candles = None
    if job.mark_root:
        try:
            mark_candles = load_kline_series(
                job.mark_root,
                job.symbol,
                job.interval,
                job.start_period,
                job.end_period,
            )
        except FileNotFoundError:
            pass

    funding = None
    if job.funding_root:
        funding_path = Path(job.funding_root) / f"{job.symbol}.csv"
        if funding_path.exists():
            rates = load_funding_csv(funding_path, job.symbol)
            if rates:
                funding = FundingSeries(rates)

    local_config = replace(
        job.config,
        risk=replace(job.config.risk, max_positions=10_000, daily_loss_limit=float("inf")),
    )
    result: dict[str, object] = {
        "symbol": job.symbol,
        "candles": len(candles),
        "variants": {},
    }
    variant_results: dict[str, object] = {}
    for variant in job.variants:
        variant_config = variant.apply(local_config)
        strategy_run = build_strategy(variant_config).generate(candles)
        backtest = BacktestEngine(variant_config).run(
            candles,
            strategy_run.signals,
            funding,
            mark_candles,
        )
        buckets = {name: _empty_metrics() for name in ("train", "validation", "test")}
        for trade in backtest.trades:
            _add_trade(buckets[_bucket_for_trade(trade, job)], trade)
        variant_results[variant.name] = {
            "signals": len(strategy_run.signals),
            "rejected_by_risk": strategy_run.rejected_by_risk,
            "metrics": {name: _finalize_metrics(value) for name, value in buckets.items()},
        }
    result["variants"] = variant_results
    return result


def merge_symbol_results(
    results: Iterable[dict[str, object]],
    variants: Iterable[StrategyVariant],
) -> dict[str, dict[str, object]]:
    variant_list = list(variants)
    merged: dict[str, dict[str, object]] = {
        variant.name: {
            "signals": 0,
            "rejected_by_risk": 0,
            "metrics": {name: _empty_metrics() for name in ("train", "validation", "test")},
        }
        for variant in variant_list
    }
    for symbol_result in results:
        for variant in variant_list:
            current = merged[variant.name]
            source = symbol_result["variants"][variant.name]
            current["signals"] += source["signals"]
            current["rejected_by_risk"] += source["rejected_by_risk"]
            for bucket in ("train", "validation", "test"):
                for key, value in _metrics_as_accumulator(source["metrics"][bucket]).items():
                    current["metrics"][bucket][key] += value
    return {
        name: {
            "signals": value["signals"],
            "rejected_by_risk": value["rejected_by_risk"],
            "metrics": {
                bucket: _finalize_metrics(metrics)
                for bucket, metrics in value["metrics"].items()
            },
        }
        for name, value in merged.items()
    }


def _metrics_as_accumulator(metrics: dict[str, object]) -> dict[str, float | int]:
    samples = int(metrics["samples"])
    wins = int(metrics.get("wins", round(float(metrics["win_probability"]) * samples)))
    return {
        "samples": samples,
        "wins": wins,
        "net_pnl": float(metrics["net_pnl"]),
        "raw_pnl": float(metrics["raw_pnl"]),
        "fees": float(metrics["fees"]),
        "funding_pnl": float(metrics["funding_pnl"]),
        "slippage_cost": float(metrics["slippage_cost"]),
        "r_sum": float(metrics["expectancy_r"]) * samples,
        "gross_profit": float(metrics.get("gross_profit", 0.0)),
        "gross_loss": float(metrics.get("gross_loss", 0.0)),
    }


def rank_merged_results(
    merged: dict[str, dict[str, object]],
    min_validation_trades: int = 100,
) -> list[dict[str, object]]:
    ranked: list[dict[str, object]] = []
    for name, result in merged.items():
        validation = result["metrics"]["validation"]
        test = result["metrics"]["test"]
        train = result["metrics"]["train"]
        sufficient = validation["samples"] >= min_validation_trades
        ranked.append(
            {
                "name": name,
                "signals": result["signals"],
                "rejected_by_risk": result["rejected_by_risk"],
                "train": train,
                "validation": validation,
                "test": test,
                "sufficient_validation_sample": sufficient,
                "rank_key": (
                    float(validation["expectancy_r"])
                    if sufficient
                    else float("-inf")
                ),
                "test_positive": bool(test["net_pnl"] > 0 and test["expectancy_r"] > 0),
            }
        )
    ranked.sort(
        key=lambda item: (
            item["sufficient_validation_sample"],
            item["validation"]["expectancy_r"],
            item["validation"]["profit_factor"],
        ),
        reverse=True,
    )
    for index, item in enumerate(ranked, start=1):
        item["rank"] = index
    return ranked
