from __future__ import annotations

import argparse
import csv
import json
import time
from contextlib import nullcontext
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .backtest import BacktestEngine
from .calibration import ScoreCalibrator, classify_tiers, temporal_split
from .config import load_config
from .data import (
    audit_data_root,
    load_funding_csv,
    load_funding_json,
    load_kline_file,
    load_kline_series,
    has_kline_series,
    validate_candles,
)
from .funding import FundingSeries
from .gmail_sender import GmailSmtpSender
from .live import BinanceFuturesPublicClient
from .portfolio import (
    PortfolioBacktestEngine,
    group_trade_metrics,
    merge_trade_streams,
    trade_breakdown,
)
from .resample import resample_candles
from .search import (
    SEARCH_AXES,
    SearchJob,
    build_variants,
    evaluate_symbol,
    merge_symbol_results,
    rank_merged_results,
)
from .strategy import build_strategy
from .scanner import DualShadowScanner, ShadowScanner
from .shadow import ShadowStateStore, build_forward_report
from .supabase_sink import SupabaseShadowStateStore


def _write_candles(path: Path, candles) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "open_time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_time",
                "quote_volume",
                "count",
            ]
        )
        for candle in candles:
            writer.writerow(
                [
                    candle.open_time_ms,
                    candle.open,
                    candle.high,
                    candle.low,
                    candle.close,
                    candle.volume,
                    candle.close_time_ms,
                    candle.quote_volume,
                    candle.trade_count,
                ]
            )


def _load_symbols_csv(
    path: str | Path,
    max_symbols: int | None = None,
    symbol_offset: int = 0,
    min_listing_age_days: int = 0,
    as_of_ms: int | None = None,
) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            symbol = str(row.get("symbol") or "").strip()
            if not symbol or symbol in seen:
                continue
            if row.get("quoteAsset") != "USDT":
                continue
            if row.get("contractType") != "PERPETUAL":
                continue
            if row.get("status") != "TRADING":
                continue
            if min_listing_age_days > 0:
                try:
                    onboard_ms = int(row.get("onboardDate") or 0)
                except ValueError:
                    onboard_ms = 0
                reference_ms = as_of_ms or int(time.time() * 1000)
                if onboard_ms <= 0 or reference_ms - onboard_ms < min_listing_age_days * 86_400_000:
                    continue
            seen.add(symbol)
            symbols.append(symbol)
    symbols.sort()
    if symbol_offset < 0:
        raise ValueError("symbol_offset must be non-negative")
    end = symbol_offset + max_symbols if max_symbols else None
    return symbols[symbol_offset:end]


def _sample_symbols(symbols: list[str], max_symbols: int | None) -> list[str]:
    if not max_symbols or max_symbols >= len(symbols):
        return symbols
    if max_symbols <= 0:
        raise ValueError("max_symbols must be positive")
    if max_symbols == 1:
        return [symbols[len(symbols) // 2]]
    indexes = {
        round(index * (len(symbols) - 1) / (max_symbols - 1))
        for index in range(max_symbols)
    }
    return [symbol for index, symbol in enumerate(symbols) if index in indexes]


def _period_start_ms(period: str) -> int:
    moment = datetime.strptime(period, "%Y-%m").replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


@dataclass(frozen=True)
class PortfolioJob:
    index: int
    symbol: str
    klines_root: str
    mark_root: str | None
    funding_root: str | None
    interval: str
    start_period: str | None
    end_period: str | None
    config: object


def _evaluate_portfolio_symbol(job: PortfolioJob) -> dict[str, object]:
    try:
        candles = load_kline_series(
            job.klines_root,
            job.symbol,
            job.interval,
            job.start_period,
            job.end_period,
        )
    except FileNotFoundError:
        return {
            "index": job.index,
            "symbol": job.symbol,
            "missing_klines": True,
        }

    local_config = replace(
        job.config,
        risk=replace(job.config.risk, max_positions=10_000, daily_loss_limit=float("inf")),
    )
    strategy_run = build_strategy(local_config).generate(candles)
    has_mark = bool(
        job.mark_root
        and has_kline_series(
            job.mark_root,
            job.symbol,
            job.interval,
            job.start_period,
            job.end_period,
        )
    )
    funding_path = (
        Path(job.funding_root) / f"{job.symbol}.csv"
        if job.funding_root
        else None
    )
    has_funding = bool(funding_path and funding_path.exists())

    funding = None
    if funding_path and has_funding:
        rates = load_funding_csv(funding_path, job.symbol)
        if rates:
            funding = FundingSeries(rates)
            if local_config.strategy.max_abs_funding_rate > 0:
                strategy_run = replace(
                    strategy_run,
                    signals=funding.filter_signals(
                        strategy_run.signals,
                        local_config.strategy.max_abs_funding_rate,
                    ),
                )

    if not strategy_run.signals:
        return {
            "index": job.index,
            "symbol": job.symbol,
            "missing_klines": False,
            "candles": len(candles),
            "signals": 0,
            "trades": [],
            "skipped_by_entry_deviation": 0,
            "has_mark": has_mark,
            "has_funding": has_funding,
        }

    mark_candles = None
    if has_mark:
        mark_candles = load_kline_series(
            job.mark_root,
            job.symbol,
            job.interval,
            job.start_period,
            job.end_period,
        )

    local_report = BacktestEngine(local_config).run(
        candles,
        strategy_run.signals,
        funding,
        mark_candles,
    )
    return {
        "index": job.index,
        "symbol": job.symbol,
        "missing_klines": False,
        "candles": len(candles),
        "signals": len(strategy_run.signals),
        "trades": local_report.trades,
        "skipped_by_entry_deviation": local_report.skipped_by_entry_deviation,
        "has_mark": has_mark,
        "has_funding": has_funding,
    }


def _calibration_output(trades, args) -> dict[str, object]:
    split = temporal_split(
        trades,
        train_ratio=args.train_ratio,
        validation_ratio=args.validation_ratio,
    )
    calibrator = ScoreCalibrator(
        min_samples=args.min_samples,
        min_a_probability=args.min_a_probability,
        min_a_expectancy_r=args.min_a_expectancy_r,
    )
    buckets = calibrator.fit(split.train)

    def tier_metrics(records):
        return {
            tier: group_trade_metrics(grouped)
            for tier, grouped in classify_tiers(records, calibrator).items()
        }

    a_scores = [bucket.lower_bound for bucket in buckets if bucket.tier == "A"]
    return {
        "split_ratios": {
            "train": args.train_ratio,
            "validation": args.validation_ratio,
            "test": 1.0 - args.train_ratio - args.validation_ratio,
        },
        "counts": {
            "train": len(split.train),
            "validation": len(split.validation),
            "test": len(split.test),
        },
        "thresholds": {
            "min_samples": args.min_samples,
            "min_a_probability": args.min_a_probability,
            "min_a_expectancy_r": args.min_a_expectancy_r,
            "a_min_score": min(a_scores) if a_scores else None,
        },
        "train_buckets": [asdict(bucket) for bucket in buckets],
        "train": group_trade_metrics(split.train),
        "validation": {
            "overall": group_trade_metrics(split.validation),
            "by_tier": tier_metrics(split.validation),
        },
        "test": {
            "overall": group_trade_metrics(split.test),
            "by_tier": tier_metrics(split.test),
        },
    }


def _run_strategy_search(args) -> int:
    config = load_config(args.config)
    all_symbols = _load_symbols_csv(args.symbols_file)
    symbols = _sample_symbols(all_symbols, args.max_symbols)
    if not symbols:
        raise ValueError(f"no USDT perpetual symbols found in {args.symbols_file}")
    train_end_ms = _period_start_ms(args.train_end_period)
    validation_end_ms = _period_start_ms(args.validation_end_period)
    if not (
        _period_start_ms(args.start_period) < train_end_ms < validation_end_ms
        and validation_end_ms < _period_start_ms(args.end_period) + 32 * 24 * 60 * 60 * 1000
    ):
        raise ValueError("search split periods must be ordered inside the requested data range")

    variants = build_variants(config, args.max_variants, args.seed)
    jobs = [
        SearchJob(
            symbol=symbol,
            klines_root=args.klines_root,
            mark_root=args.mark_root,
            funding_root=args.funding_root,
            interval=args.interval,
            start_period=args.start_period,
            end_period=args.end_period,
            train_end_ms=train_end_ms,
            validation_end_ms=validation_end_ms,
            config=config,
            variants=tuple(variants),
        )
        for symbol in symbols
    ]
    symbol_results: list[dict[str, object]] = []
    worker_count = max(1, min(args.workers, len(jobs)))
    with ProcessPoolExecutor(max_workers=worker_count) as executor:
        for index, result in enumerate(executor.map(evaluate_symbol, jobs), start=1):
            symbol_results.append(result)
            print(
                f"[search] {index}/{len(jobs)} {result['symbol']} "
                f"candles={result['candles']}",
                flush=True,
            )

    merged = merge_symbol_results(symbol_results, variants)
    ranked = rank_merged_results(merged, args.min_validation_trades)
    result = {
        "scope": {
            "symbols_available": len(all_symbols),
            "symbols_sampled": len(symbols),
            "sampled_symbols": symbols,
            "start_period": args.start_period,
            "end_period": args.end_period,
            "train_end_period": args.train_end_period,
            "validation_end_period": args.validation_end_period,
            "workers": worker_count,
            "mark_root": bool(args.mark_root),
            "funding_root": bool(args.funding_root),
        },
        "search_space": {
            "axes": {
                key: list(values)
                for key, values in SEARCH_AXES.items()
            },
            "max_variants": args.max_variants,
            "seed": args.seed,
            "variants": [variant.as_dict() for variant in variants],
        },
        "ranking": {
            "primary": "validation.expectancy_r",
            "secondary": "validation.profit_factor",
            "min_validation_trades": args.min_validation_trades,
        },
        "results": ranked,
    }
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(payload + "\n", encoding="utf-8")
        print(f"[search] report={report_path}")
    print(payload)
    return 0


def _run_portfolio_backtest(args) -> int:
    config = load_config(args.config)
    symbols = _load_symbols_csv(
        args.symbols_file,
        args.max_symbols,
        args.symbol_offset,
        args.min_listing_age_days,
        _period_start_ms(args.start_period),
    )
    if not symbols:
        raise ValueError(f"no USDT perpetual symbols found in {args.symbols_file}")

    symbols_with_klines = 0
    symbols_with_mark = 0
    symbols_with_funding = 0
    total_signals = 0
    local_trades = 0
    skipped_by_entry_deviation = 0
    skipped_symbols: list[str] = []

    jobs = [
        PortfolioJob(
            index=index,
            symbol=symbol,
            klines_root=args.klines_root,
            mark_root=args.mark_root,
            funding_root=args.funding_root,
            interval=args.interval,
            start_period=args.start_period,
            end_period=args.end_period,
            config=config,
        )
        for index, symbol in enumerate(symbols, start=1)
    ]
    worker_count = max(1, min(args.workers, len(jobs)))
    trade_streams: list[list] = []
    process_count = max(0, min(args.processes, len(jobs)))
    if process_count > 1:
        pool_context = ProcessPoolExecutor(max_workers=process_count)
        active_workers = process_count
        worker_mode = "processes"
    elif worker_count > 1:
        pool_context = ThreadPoolExecutor(max_workers=worker_count)
        active_workers = worker_count
        worker_mode = "threads"
    else:
        pool_context = nullcontext()
        active_workers = 1
        worker_mode = "serial"
    with pool_context as executor:
        results = (
            executor.map(_evaluate_portfolio_symbol, jobs)
            if executor is not None
            else map(_evaluate_portfolio_symbol, jobs)
        )
        for completed, result in enumerate(results, start=1):
            if result.get("missing_klines"):
                skipped_symbols.append(str(result["symbol"]))
                continue
            symbols_with_klines += 1
            symbols_with_mark += int(bool(result.get("has_mark")))
            symbols_with_funding += int(bool(result.get("has_funding")))
            total_signals += int(result["signals"])
            trades = list(result["trades"])
            local_trades += len(trades)
            skipped_by_entry_deviation += int(
                result.get("skipped_by_entry_deviation", 0)
            )
            trade_streams.append(trades)
            if completed == 1 or completed % 25 == 0 or completed == len(jobs):
                print(
                    f"[portfolio] {completed}/{len(jobs)} {result['symbol']} "
                    f"candles={result['candles']} signals={result['signals']} "
                    f"trades={len(trades)} workers={active_workers} mode={worker_mode}",
                    flush=True,
                )

    merged_trades = list(merge_trade_streams(trade_streams))
    if args.trades_report:
        serialized_trades = []
        for trade in merged_trades:
            payload = asdict(trade)
            payload["direction"] = trade.direction.value
            serialized_trades.append(payload)
        serialized_payload = json.dumps(
            serialized_trades,
            ensure_ascii=False,
            indent=2,
        )
        if args.trades_report == "-":
            print("__CRYPTOSIGNAL_TRADES_JSON__", flush=True)
            print(serialized_payload, flush=True)
        else:
            trades_path = Path(args.trades_report)
            trades_path.parent.mkdir(parents=True, exist_ok=True)
            trades_path.write_text(serialized_payload + "\n", encoding="utf-8")
    if args.trades_only:
        print(
            "__CRYPTOSIGNAL_UNIVERSE_JSON__",
            flush=True,
        )
        print(
            json.dumps(
                {
                    "symbols_requested": len(symbols),
                    "symbols_with_klines": symbols_with_klines,
                    "symbols_with_mark": symbols_with_mark,
                    "symbols_with_funding": symbols_with_funding,
                    "symbols_skipped": len(skipped_symbols),
                    "signals": total_signals,
                    "local_trades": local_trades,
                    "skipped_by_entry_deviation": skipped_by_entry_deviation,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 0
    portfolio = PortfolioBacktestEngine(config).run(merged_trades)
    calibration = _calibration_output(merged_trades, args)
    calibration["source"] = "all_local_trades_before_portfolio_gates"
    result = {
        "universe": {
            "symbols_requested": len(symbols),
            "min_listing_age_days": args.min_listing_age_days,
            "symbols_with_klines": symbols_with_klines,
            "symbols_with_mark": symbols_with_mark,
            "symbols_with_funding": symbols_with_funding,
            "symbols_skipped": len(skipped_symbols),
            "skipped_symbol_sample": skipped_symbols[:20],
            "signals": total_signals,
            "local_trades": local_trades,
            "skipped_by_entry_deviation": skipped_by_entry_deviation,
            "workers": active_workers,
            "worker_mode": worker_mode,
        },
        "risk_model": {
            "dynamic_leverage": config.risk.dynamic_leverage,
            "max_leverage": config.risk.max_leverage,
            "liquidation_buffer_ratio": config.risk.liquidation_buffer_ratio,
        },
        "signal_filters": {
            "min_quote_volume": config.strategy.min_quote_volume,
            "max_abs_funding_rate": config.strategy.max_abs_funding_rate,
        },
        "execution_model": {
            "strategy_version": config.notifications.strategy_version,
            "entry_rule": "signal_close_then_next_bar_open_plus_configured_delay",
            "additional_entry_delay_bars": config.notifications.entry_delay_bars,
            "additional_entry_delay_minutes": (
                config.notifications.entry_delay_bars
                * config.strategy.signal_interval_minutes
            ),
            "max_entry_deviation_atr": (
                config.notifications.max_entry_deviation_atr
            ),
            "notification_mode": config.notifications.mode,
            "calibrated_tier": config.notifications.calibrated_tier,
        },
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
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(payload + "\n", encoding="utf-8")
        print(f"[portfolio] report={report_path}")
    print(payload)
    return 0


def _run_shadow_scan(args) -> int:
    config = load_config(args.config)
    symbols = None
    if args.symbols_file:
        if args.top_symbols:
            raise ValueError("--top-symbols requires live exchangeInfo; omit --symbols-file")
        symbols = _load_symbols_csv(
            args.symbols_file,
            args.max_symbols,
            args.symbol_offset,
            args.min_listing_age_days,
            int(time.time() * 1000),
        )
        if not symbols:
            raise ValueError(f"no USDT perpetual symbols found in {args.symbols_file}")
    client = BinanceFuturesPublicClient(
        base_url=args.base_url,
        timeout_seconds=args.timeout_seconds,
        retries=args.retries,
    )
    if symbols is None:
        symbols = client.list_usdt_perpetual_symbols(
            min_listing_age_days=args.min_listing_age_days,
            min_quote_volume=args.min_quote_volume,
            top_n=args.top_symbols,
        )
        if not symbols:
            raise ValueError("no live USDT perpetual symbols passed the universe filters")
    scanner = ShadowScanner(
        config=config,
        store=ShadowStateStore(args.state),
        client=client,
        symbols=symbols,
        interval=args.interval,
        kline_limit=args.kline_limit,
        workers=args.workers,
    )
    if args.loop:
        try:
            scanner.run_forever(args.interval_seconds)
        except KeyboardInterrupt:
            print("[shadow] stopped", flush=True)
        return 0
    result = scanner.scan_once()
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    return 0


def _run_forward_report(args) -> int:
    config = load_config(args.config)
    ledger = ShadowStateStore(args.state).load(config)
    report = build_forward_report(ledger)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(payload + "\n", encoding="utf-8")
        print(f"[forward-report] report={report_path}")
    print(payload)
    return 0


def _run_dual_shadow_scan(args) -> int:
    immediate_config = load_config(args.immediate_config)
    delayed_config = load_config(args.delayed_config)
    client = BinanceFuturesPublicClient(
        base_url=args.base_url,
        timeout_seconds=args.timeout_seconds,
        retries=args.retries,
    )
    symbols = client.list_usdt_perpetual_symbols(
        min_listing_age_days=args.min_listing_age_days,
        min_quote_volume=args.min_quote_volume,
        top_n=args.top_symbols,
    )
    if not symbols:
        raise ValueError("no live USDT perpetual symbols passed the universe filters")
    scanner = DualShadowScanner(
        immediate_config=immediate_config,
        delayed_config=delayed_config,
        immediate_store=SupabaseShadowStateStore.from_env("v14-profit-stable"),
        delayed_store=SupabaseShadowStateStore.from_env("v14-email-delay-control"),
        client=client,
        symbols=symbols,
        interval=args.interval,
        kline_limit=args.kline_limit,
        workers=args.workers,
        email_sender=GmailSmtpSender.from_env(),
    )
    print(json.dumps(scanner.scan_once(), ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CryptoSignal local research MVP")
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit_parser = subparsers.add_parser("audit", help="audit local data files")
    audit_parser.add_argument("--root", required=True)

    inspect_parser = subparsers.add_parser("inspect-csv", help="inspect one kline CSV or ZIP")
    inspect_parser.add_argument("--path", required=True)
    inspect_parser.add_argument("--limit", type=int, default=3)

    series_parser = subparsers.add_parser(
        "inspect-series", help="inspect a multi-month kline series"
    )
    series_parser.add_argument("--root", required=True)
    series_parser.add_argument("--symbol", required=True)
    series_parser.add_argument("--interval", default="5m")
    series_parser.add_argument("--start-period")
    series_parser.add_argument("--end-period")

    resample_parser = subparsers.add_parser("resample", help="aggregate a kline CSV")
    resample_parser.add_argument("--input", required=True)
    resample_parser.add_argument("--output", required=True)
    resample_parser.add_argument("--minutes", type=int, choices=(15, 30), required=True)

    backtest_parser = subparsers.add_parser("backtest", help="run the single-symbol MVP backtest")
    backtest_parser.add_argument("--csv")
    backtest_parser.add_argument("--root")
    backtest_parser.add_argument("--symbol")
    backtest_parser.add_argument("--interval", default="5m")
    backtest_parser.add_argument("--start-period")
    backtest_parser.add_argument("--end-period")
    backtest_parser.add_argument("--config", default="configs/default.toml")
    backtest_parser.add_argument("--funding-json")
    backtest_parser.add_argument("--mark-root")

    portfolio_parser = subparsers.add_parser(
        "portfolio-backtest", help="run a full-universe portfolio backtest"
    )
    portfolio_parser.add_argument("--klines-root", required=True)
    portfolio_parser.add_argument("--mark-root")
    portfolio_parser.add_argument("--funding-root")
    portfolio_parser.add_argument("--symbols-file", required=True)
    portfolio_parser.add_argument("--interval", default="5m")
    portfolio_parser.add_argument("--start-period", default="2025-08")
    portfolio_parser.add_argument("--end-period", default="2026-07")
    portfolio_parser.add_argument("--max-symbols", type=int)
    portfolio_parser.add_argument("--symbol-offset", type=int, default=0)
    portfolio_parser.add_argument("--min-listing-age-days", type=int, default=0)
    portfolio_parser.add_argument("--config", default="configs/default.toml")
    portfolio_parser.add_argument("--report")
    portfolio_parser.add_argument("--trades-report")
    portfolio_parser.add_argument("--trades-only", action="store_true")
    portfolio_parser.add_argument("--workers", type=int, default=4)
    portfolio_parser.add_argument("--processes", type=int, default=0)
    portfolio_parser.add_argument("--train-ratio", type=float, default=0.6)
    portfolio_parser.add_argument("--validation-ratio", type=float, default=0.2)
    portfolio_parser.add_argument("--min-samples", type=int, default=30)
    portfolio_parser.add_argument("--min-a-probability", type=float, default=0.55)
    portfolio_parser.add_argument("--min-a-expectancy-r", type=float, default=0.10)

    search_parser = subparsers.add_parser(
        "strategy-search", help="search bounded strategy parameters on a sampled universe"
    )
    search_parser.add_argument("--klines-root", required=True)
    search_parser.add_argument("--mark-root")
    search_parser.add_argument("--funding-root")
    search_parser.add_argument("--symbols-file", required=True)
    search_parser.add_argument("--interval", default="5m")
    search_parser.add_argument("--start-period", default="2025-08")
    search_parser.add_argument("--end-period", default="2026-07")
    search_parser.add_argument("--train-end-period", default="2026-01")
    search_parser.add_argument("--validation-end-period", default="2026-04")
    search_parser.add_argument("--max-symbols", type=int, default=32)
    search_parser.add_argument("--max-variants", type=int, default=24)
    search_parser.add_argument("--seed", type=int, default=42)
    search_parser.add_argument("--workers", type=int, default=3)
    search_parser.add_argument("--min-validation-trades", type=int, default=100)
    search_parser.add_argument("--config", default="configs/default.toml")
    search_parser.add_argument("--report")

    shadow_parser = subparsers.add_parser(
        "shadow-scan",
        help="poll Binance Futures public data and advance the paper ledger",
    )
    shadow_parser.add_argument("--state", default="data/shadow/shadow-state.json")
    shadow_parser.add_argument("--symbols-file")
    shadow_parser.add_argument("--max-symbols", type=int)
    shadow_parser.add_argument("--symbol-offset", type=int, default=0)
    shadow_parser.add_argument("--interval", default="5m")
    shadow_parser.add_argument("--kline-limit", type=int, default=400)
    shadow_parser.add_argument("--workers", type=int, default=8)
    shadow_parser.add_argument("--interval-seconds", type=int, default=300)
    shadow_parser.add_argument("--min-listing-age-days", type=int, default=90)
    shadow_parser.add_argument("--min-quote-volume", type=float, default=0.0)
    shadow_parser.add_argument("--top-symbols", type=int)
    shadow_parser.add_argument("--loop", action="store_true")
    shadow_parser.add_argument("--base-url", default="https://fapi.binance.com")
    shadow_parser.add_argument("--timeout-seconds", type=float, default=15.0)
    shadow_parser.add_argument("--retries", type=int, default=2)
    shadow_parser.add_argument("--config", default="configs/default.toml")

    forward_parser = subparsers.add_parser(
        "forward-report",
        help="build a forward-validation report from shadow state",
    )
    forward_parser.add_argument("--state", default="data/shadow/shadow-state.json")
    forward_parser.add_argument("--config", default="configs/default.toml")
    forward_parser.add_argument("--report")

    dual_parser = subparsers.add_parser(
        "dual-shadow-scan",
        help="advance v14 email and delayed control ledgers from one market snapshot",
    )
    dual_parser.add_argument(
        "--immediate-config",
        default="configs/optimized-v14-profit-stable.toml",
    )
    dual_parser.add_argument(
        "--delayed-config",
        default="configs/optimized-v14-email-delay-control.toml",
    )
    dual_parser.add_argument("--interval", default="5m")
    dual_parser.add_argument("--kline-limit", type=int, default=400)
    dual_parser.add_argument("--workers", type=int, default=8)
    dual_parser.add_argument("--min-listing-age-days", type=int, default=90)
    dual_parser.add_argument("--min-quote-volume", type=float, default=0.0)
    dual_parser.add_argument("--top-symbols", type=int)
    dual_parser.add_argument("--base-url", default="https://fapi.binance.com")
    dual_parser.add_argument("--timeout-seconds", type=float, default=15.0)
    dual_parser.add_argument("--retries", type=int, default=2)

    args = parser.parse_args()
    if args.command == "audit":
        print(json.dumps(audit_data_root(args.root).as_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "inspect-csv":
        candles = load_kline_file(args.path)
        print(
            json.dumps(
                {
                    "count": len(candles),
                    "symbol": candles[0].symbol if candles else None,
                    "quality": validate_candles(candles).as_dict(),
                    "first": candles[0].__dict__ if candles else None,
                    "last": candles[-1].__dict__ if candles else None,
                    "sample": [candle.__dict__ for candle in candles[: args.limit]],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "inspect-series":
        candles = load_kline_series(
            args.root,
            args.symbol,
            args.interval,
            args.start_period,
            args.end_period,
        )
        print(
            json.dumps(
                {
                    "count": len(candles),
                    "symbol": candles[0].symbol if candles else None,
                    "quality": validate_candles(
                        candles,
                        expected_interval_minutes=int(args.interval.rstrip("m"))
                        if args.interval.endswith("m")
                        else None,
                    ).as_dict(),
                    "first": candles[0].__dict__ if candles else None,
                    "last": candles[-1].__dict__ if candles else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "resample":
        candles = load_kline_file(args.input)
        _write_candles(Path(args.output), resample_candles(candles, args.minutes))
        print(f"wrote {args.output}")
        return 0

    if args.command == "backtest":
        config = load_config(args.config)
        if args.root:
            if not args.symbol:
                parser.error("backtest with --root requires --symbol")
            candles = load_kline_series(
                args.root,
                args.symbol,
                args.interval,
                args.start_period,
                args.end_period,
            )
        elif args.csv:
            candles = load_kline_file(args.csv)
        else:
            parser.error("backtest requires either --csv or --root")
        strategy_run = build_strategy(config).generate(candles)
        funding = None
        if args.funding_json:
            funding = FundingSeries(load_funding_json(args.funding_json, candles[0].symbol))
        mark_candles = None
        if args.mark_root:
            mark_candles = load_kline_series(
                args.mark_root,
                candles[0].symbol,
                args.interval,
                args.start_period,
                args.end_period,
            )
        report = BacktestEngine(config).run(
            candles,
            strategy_run.signals,
            funding,
            mark_candles,
        )
        print(
            json.dumps(
                {
                    "symbol": candles[0].symbol if candles else None,
                    "candles": len(candles),
                    "signals": len(strategy_run.signals),
                    "rejected_by_risk": strategy_run.rejected_by_risk,
                    "trades": len(report.trades),
                    "net_pnl": report.net_pnl,
                    "win_rate": report.win_rate,
                    "profit_factor": report.profit_factor,
                    "max_drawdown": report.max_drawdown,
                    "weekly_trade_counts": report.weekly_trade_counts(config.risk.reset_timezone),
                    "skipped_by_daily_limit": report.skipped_by_daily_limit,
                    "skipped_by_position_limit": report.skipped_by_position_limit,
                    "skipped_by_entry_risk": report.skipped_by_entry_risk,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "portfolio-backtest":
        return _run_portfolio_backtest(args)

    if args.command == "strategy-search":
        return _run_strategy_search(args)

    if args.command == "dual-shadow-scan":
        return _run_dual_shadow_scan(args)

    if args.command == "shadow-scan":
        return _run_shadow_scan(args)

    if args.command == "forward-report":
        return _run_forward_report(args)

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
