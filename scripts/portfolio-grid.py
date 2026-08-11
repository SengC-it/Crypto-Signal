from __future__ import annotations

import argparse
import json
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path

from cryptosignal_core.backtest import BacktestEngine
from cryptosignal_core.cli import _load_symbols_csv, _period_start_ms
from cryptosignal_core.config import load_config
from cryptosignal_core.data import has_kline_series, load_funding_csv, load_kline_series
from cryptosignal_core.funding import FundingSeries
from cryptosignal_core.strategy import build_strategy


FILTER_OVERRIDE_NAMES = {
    "min_score",
    "min_quote_volume",
    "max_abs_funding_rate",
}


def _parse_specs(values: list[str]) -> list[tuple[str, object]]:
    specs: list[tuple[str, object]] = []
    seen: set[str] = set()
    for value in values:
        if "=" not in value:
            raise ValueError("--config must use NAME=PATH")
        name, config_spec = value.split("=", 1)
        name = name.strip()
        if not name or name in seen:
            raise ValueError(f"duplicate or empty config name: {name!r}")
        seen.add(name)
        parts = [part.strip() for part in config_spec.split(";")]
        config = load_config(parts[0])
        overrides: dict[str, float] = {}
        for part in parts[1:]:
            if "=" not in part:
                raise ValueError(f"invalid config override: {part!r}")
            field, raw_value = (item.strip() for item in part.split("=", 1))
            if field not in FILTER_OVERRIDE_NAMES:
                raise ValueError(f"unsupported filter override: {field!r}")
            overrides[field] = float(raw_value)
        if overrides:
            config = replace(config, strategy=replace(config.strategy, **overrides))
        specs.append((name, config))
    if not specs:
        raise ValueError("at least one --config is required")
    return specs


def _trade_payload(trade) -> dict[str, object]:
    payload = asdict(trade)
    payload["direction"] = trade.direction.value
    return payload


def _evaluate_symbol(
    symbol: str,
    specs: list[tuple[str, object]],
    klines_root: str,
    mark_root: str | None,
    funding_root: str | None,
    interval: str,
    start_period: str | None,
    end_period: str | None,
    fast_filter_grid: bool,
) -> dict[str, object]:
    try:
        candles = load_kline_series(
            klines_root, symbol, interval, start_period, end_period
        )
    except FileNotFoundError:
        return {"symbol": symbol, "missing_klines": True}

    local_specs = [
        (
            name,
            replace(
                config,
                risk=replace(
                    config.risk,
                    max_positions=10_000,
                    daily_loss_limit=float("inf"),
                ),
            ),
        )
        for name, config in specs
    ]
    runs: dict[str, object] = {}
    if fast_filter_grid:
        first_config = local_specs[0][1]
        comparable_strategy = replace(
            first_config.strategy,
            min_score=0.0,
            min_quote_volume=0.0,
            max_abs_funding_rate=0.0,
        )
        for _, config in local_specs[1:]:
            if config.risk != first_config.risk or config.costs != first_config.costs:
                raise ValueError("fast filter grid requires identical risk and cost settings")
            if replace(
                config.strategy,
                min_score=0.0,
                min_quote_volume=0.0,
                max_abs_funding_rate=0.0,
            ) != comparable_strategy:
                raise ValueError(
                    "fast filter grid only supports score, quote-volume, and funding overrides"
                )
        base_config = replace(
            first_config,
            strategy=replace(
                first_config.strategy,
                min_score=min(config.strategy.min_score for _, config in local_specs),
                min_quote_volume=min(
                    config.strategy.min_quote_volume for _, config in local_specs
                ),
                max_abs_funding_rate=0.0,
            ),
        )
        base_run = build_strategy(base_config).generate(candles)
        runs = {name: (config, base_run) for name, config in local_specs}
    else:
        for name, config in local_specs:
            runs[name] = (config, build_strategy(config).generate(candles))
    any_signal = any(bool(run.signals) for _, run in runs.values())

    has_mark = bool(
        mark_root
        and has_kline_series(
            mark_root, symbol, interval, start_period, end_period
        )
    )
    funding_path = Path(funding_root) / f"{symbol}.csv" if funding_root else None
    has_funding = bool(funding_path and funding_path.exists())

    mark_candles = None
    if any_signal and has_mark:
        mark_candles = load_kline_series(
            mark_root, symbol, interval, start_period, end_period
        )

    funding = None
    if any_signal and funding_path and has_funding:
        rates = load_funding_csv(funding_path, symbol)
        if rates:
            funding = FundingSeries(rates)

    result: dict[str, object] = {
        "symbol": symbol,
        "missing_klines": False,
        "candles": len(candles),
        "has_mark": has_mark,
        "has_funding": has_funding,
        "variants": {},
    }
    variants = result["variants"]
    assert isinstance(variants, dict)
    for name, (config, strategy_run) in runs.items():
        signals = list(strategy_run.signals)
        if fast_filter_grid:
            signals = [
                signal
                for signal in signals
                if signal.score >= config.strategy.min_score
                and candles[signal.entry_index].quote_volume
                >= config.strategy.min_quote_volume
            ]
        if funding is not None and config.strategy.max_abs_funding_rate > 0:
            signals = funding.filter_signals(
                signals,
                config.strategy.max_abs_funding_rate,
            )
        if not signals:
            variants[name] = {"signals": 0, "trades": []}
            continue
        report = BacktestEngine(config).run(
            candles,
            signals,
            funding,
            mark_candles,
        )
        variants[name] = {
            "signals": len(signals),
            "trades": [_trade_payload(trade) for trade in report.trades],
        }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", action="append", required=True)
    parser.add_argument("--klines-root", required=True)
    parser.add_argument("--mark-root")
    parser.add_argument("--funding-root")
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--interval", default="5m")
    parser.add_argument("--start-period", default="2025-08")
    parser.add_argument("--end-period", default="2026-07")
    parser.add_argument("--max-symbols", type=int)
    parser.add_argument("--symbol-offset", type=int, default=0)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--processes", type=int, default=0)
    parser.add_argument("--min-listing-age-days", type=int, default=0)
    parser.add_argument("--fast-filter-grid", action="store_true")
    parser.add_argument("--output")
    args = parser.parse_args()

    specs = _parse_specs(args.config)
    symbols = _load_symbols_csv(
        args.symbols_file,
        args.max_symbols,
        args.symbol_offset,
        args.min_listing_age_days,
        _period_start_ms(args.start_period),
    )
    if not symbols:
        raise ValueError("no symbols selected")

    evaluate = partial(
        _evaluate_symbol,
        specs=specs,
        klines_root=args.klines_root,
        mark_root=args.mark_root,
        funding_root=args.funding_root,
        interval=args.interval,
        start_period=args.start_period,
        end_period=args.end_period,
        fast_filter_grid=args.fast_filter_grid,
    )

    requested_workers = args.processes if args.processes > 0 else args.workers
    worker_count = max(1, min(requested_workers, len(symbols)))
    executor_type = ProcessPoolExecutor if args.processes > 0 else ThreadPoolExecutor
    with executor_type(max_workers=worker_count) as executor:
        results = list(executor.map(evaluate, symbols))

    names = [name for name, _ in specs]
    trades = {name: [] for name in names}
    signals = {name: 0 for name in names}
    symbols_with_klines = 0
    symbols_with_mark = 0
    symbols_with_funding = 0
    skipped = []
    for result in results:
        if result.get("missing_klines"):
            skipped.append(result["symbol"])
            continue
        symbols_with_klines += 1
        symbols_with_mark += int(bool(result.get("has_mark")))
        symbols_with_funding += int(bool(result.get("has_funding")))
        variants = result["variants"]
        assert isinstance(variants, dict)
        for name in names:
            variant = variants[name]
            signals[name] += int(variant["signals"])
            trades[name].extend(variant["trades"])

    universe = {
        "symbols_requested": len(symbols),
        "symbols_with_klines": symbols_with_klines,
        "symbols_with_mark": symbols_with_mark,
        "symbols_with_funding": symbols_with_funding,
        "symbols_skipped": len(skipped),
        "signals": signals,
        "local_trades": {name: len(trades[name]) for name in names},
        "workers": worker_count,
        "worker_mode": "processes" if args.processes > 0 else "threads",
        "min_listing_age_days": args.min_listing_age_days,
        "filters": {
            name: {
                "min_score": config.strategy.min_score,
                "min_quote_volume": config.strategy.min_quote_volume,
                "max_abs_funding_rate": config.strategy.max_abs_funding_rate,
            }
            for name, config in specs
        },
        "skipped_symbol_sample": skipped[:20],
    }
    payload = {"universe": universe, "trades": trades}
    rendered = json.dumps(payload, ensure_ascii=False)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered + "\n", encoding="utf-8")
        print(f"[grid] output={output_path}")
        print(json.dumps(universe, ensure_ascii=False, indent=2))
    else:
        print("__CRYPTOSIGNAL_GRID_JSON__", flush=True)
        print(rendered, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
