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


def _load_trades(path: Path) -> list[BacktestTrade]:
    records = json.loads(path.read_text(encoding="utf-8"))
    return [
        BacktestTrade(
            **{
                **record,
                "direction": Direction(record["direction"]),
            }
        )
        for record in records
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--chunk-reports", nargs="+", required=True)
    parser.add_argument("--trades-reports", nargs="+", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument(
        "--cost-multiplier",
        type=float,
        default=1.0,
        help="Scale fees and slippage for a cost stress test.",
    )
    args = parser.parse_args()
    if len(args.chunk_reports) != len(args.trades_reports):
        raise ValueError("chunk-reports and trades-reports must have equal length")
    if args.cost_multiplier <= 0:
        raise ValueError("cost-multiplier must be positive")

    config = load_config(args.config)
    chunk_payloads = [
        json.loads(Path(path).read_text(encoding="utf-8"))
        for path in args.chunk_reports
    ]
    trade_streams = [_load_trades(Path(path)) for path in args.trades_reports]
    merged_trades = list(merge_trade_streams(trade_streams))
    if args.cost_multiplier != 1.0:
        merged_trades = [
            replace(
                trade,
                fees=trade.fees * args.cost_multiplier,
                slippage_cost=trade.slippage_cost * args.cost_multiplier,
                net_pnl=(
                    trade.raw_pnl
                    + trade.funding_pnl
                    - (trade.fees + trade.slippage_cost) * args.cost_multiplier
                ),
            )
            for trade in merged_trades
        ]
    portfolio = PortfolioBacktestEngine(config).run(merged_trades)
    calibration_args = Namespace(
        train_ratio=0.6,
        validation_ratio=0.2,
        min_samples=30,
        min_a_probability=0.55,
        min_a_expectancy_r=0.10,
    )
    calibration = _calibration_output(merged_trades, calibration_args)
    calibration["source"] = "all_local_trades_before_portfolio_gates"
    universe_keys = (
        "symbols_requested",
        "symbols_with_klines",
        "symbols_with_mark",
        "symbols_with_funding",
        "symbols_skipped",
        "signals",
        "local_trades",
    )
    universe = {
        key: sum(int(payload["universe"].get(key, 0)) for payload in chunk_payloads)
        for key in universe_keys
    }
    universe["workers"] = "chunked-threadpool"
    universe["skipped_symbol_sample"] = [
        symbol
        for payload in chunk_payloads
        for symbol in payload["universe"].get("skipped_symbol_sample", [])
    ][:20]
    result = {
        "universe": universe,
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
