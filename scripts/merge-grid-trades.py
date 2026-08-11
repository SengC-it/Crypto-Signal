from __future__ import annotations

import argparse
import json
import sys
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cryptosignal_core.cli import _calibration_output  # noqa: E402
from cryptosignal_core.config import load_config  # noqa: E402
from cryptosignal_core.models import BacktestTrade, Direction  # noqa: E402
from cryptosignal_core.portfolio import (  # noqa: E402
    PortfolioBacktestEngine,
    merge_trade_streams,
    trade_breakdown,
)


def _parse_specs(values: list[str]) -> list[tuple[str, object]]:
    specs: list[tuple[str, object]] = []
    seen: set[str] = set()
    for value in values:
        if "=" not in value:
            raise ValueError("--config must use NAME=PATH")
        name, path = value.split("=", 1)
        if not name or name in seen:
            raise ValueError(f"duplicate or empty config name: {name!r}")
        seen.add(name)
        specs.append((name, load_config(path)))
    return specs


def _trade(record: dict[str, object]) -> BacktestTrade:
    return BacktestTrade(
        **{
            **record,
            "direction": Direction(record["direction"]),
        }
    )


def _stress(trades: list[BacktestTrade], multiplier: float) -> list[BacktestTrade]:
    if multiplier == 1.0:
        return trades
    return [
        replace(
            trade,
            fees=trade.fees * multiplier,
            slippage_cost=trade.slippage_cost * multiplier,
            net_pnl=(
                trade.raw_pnl
                + trade.funding_pnl
                - (trade.fees + trade.slippage_cost) * multiplier
            ),
        )
        for trade in trades
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", action="append", required=True)
    parser.add_argument("--chunk-payloads", nargs="+", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--cost-multiplier", type=float, default=1.0)
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    if args.cost_multiplier <= 0:
        raise ValueError("cost-multiplier must be positive")

    specs = _parse_specs(args.config)
    names = [name for name, _ in specs]
    payloads = [
        json.loads(Path(path).read_text(encoding="utf-8"))
        for path in args.chunk_payloads
    ]
    streams = {name: [] for name in names}
    for payload in payloads:
        for name in names:
            streams[name].append([_trade(record) for record in payload["trades"][name]])

    calibration_args = Namespace(
        train_ratio=0.6,
        validation_ratio=0.2,
        min_samples=30,
        min_a_probability=0.55,
        min_a_expectancy_r=0.10,
    )
    variant_results: dict[str, object] = {}
    for name, config in specs:
        merged = list(merge_trade_streams(streams[name]))
        merged = _stress(merged, args.cost_multiplier)
        portfolio = PortfolioBacktestEngine(config).run(merged)
        calibration = _calibration_output(merged, calibration_args)
        calibration["source"] = "all_local_trades_before_portfolio_gates"
        variant_results[name] = {
            "local_trades": len(merged),
            "portfolio": {
                "candidates": portfolio.candidates,
                "accepted_trades": len(portfolio.trades),
                "final_equity": config.risk.account_equity + portfolio.net_pnl,
                "net_pnl": portfolio.net_pnl,
                "raw_pnl": portfolio.raw_pnl,
                "fees": portfolio.fees,
                "funding_pnl": portfolio.funding_pnl,
                "slippage_cost": portfolio.slippage_cost,
                "win_rate": portfolio.win_rate,
                "profit_factor": portfolio.profit_factor,
                "max_drawdown": portfolio.max_drawdown,
                "skipped_by_daily_limit": portfolio.skipped_by_daily_limit,
                "skipped_by_position_limit": portfolio.skipped_by_position_limit,
                "skipped_by_symbol_direction": portfolio.skipped_by_symbol_direction,
                "skipped_by_account_floor": portfolio.skipped_by_account_floor,
                "weekly_trade_counts": portfolio.weekly_trade_counts(
                    config.risk.reset_timezone
                ),
                "breakdown": trade_breakdown(portfolio.trades),
            },
            "calibration": calibration,
        }

    common = {
        "symbols_requested": sum(
            int(payload["universe"].get("symbols_requested", 0))
            for payload in payloads
        ),
        "symbols_with_klines": sum(
            int(payload["universe"].get("symbols_with_klines", 0))
            for payload in payloads
        ),
        "symbols_with_mark": sum(
            int(payload["universe"].get("symbols_with_mark", 0))
            for payload in payloads
        ),
        "symbols_with_funding": sum(
            int(payload["universe"].get("symbols_with_funding", 0))
            for payload in payloads
        ),
        "symbols_skipped": sum(
            int(payload["universe"].get("symbols_skipped", 0))
            for payload in payloads
        ),
        "workers": "chunked-grid",
    }
    common["signals_by_config"] = {
        name: sum(
            int(payload["universe"]["signals"].get(name, 0))
            for payload in payloads
        )
        for name in names
    }
    common["local_trades_by_config"] = {
        name: sum(
            int(payload["universe"]["local_trades"].get(name, 0))
            for payload in payloads
        )
        for name in names
    }
    common["skipped_symbol_sample"] = [
        symbol
        for payload in payloads
        for symbol in payload["universe"].get("skipped_symbol_sample", [])
    ][:20]
    result = {
        "cost_multiplier": args.cost_multiplier,
        "universe": common,
        "variants": variant_results,
    }
    if args.summary_only:
        result["variants"] = {
            name: {
                "local_trades": value["local_trades"],
                "portfolio": {
                    key: value["portfolio"][key]
                    for key in (
                        "candidates",
                        "accepted_trades",
                        "final_equity",
                        "net_pnl",
                        "raw_pnl",
                        "fees",
                        "funding_pnl",
                        "slippage_cost",
                        "win_rate",
                        "profit_factor",
                        "max_drawdown",
                        "skipped_by_daily_limit",
                        "skipped_by_position_limit",
                        "skipped_by_symbol_direction",
                        "skipped_by_account_floor",
                    )
                },
                "calibration": {
                    "counts": value["calibration"]["counts"],
                    "train": value["calibration"]["train"],
                    "validation": value["calibration"]["validation"]["overall"],
                    "test": value["calibration"]["test"]["overall"],
                },
            }
            for name, value in variant_results.items()
        }
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.report == "-":
        print(rendered)
    else:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
