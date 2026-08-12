from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable

from .config import AppConfig
from .live import BinanceFuturesPublicClient, MarkSnapshot
from .models import Candle, FundingRate, SignalCandidate
from .shadow import ShadowLedger, ShadowStateStore
from .supabase_sink import SupabaseResultSink
from .strategy import build_strategy


@dataclass(frozen=True)
class ShadowScanResult:
    timestamp_ms: int
    symbols_requested: int
    symbols_with_klines: int
    symbols_with_closed_candles: int
    mark_snapshots: int
    data_errors: dict[str, str]
    strategy_errors: dict[str, str]
    ledger: dict[str, object]

    def as_dict(self) -> dict[str, object]:
        return {
            "timestamp_ms": self.timestamp_ms,
            "symbols_requested": self.symbols_requested,
            "symbols_with_klines": self.symbols_with_klines,
            "symbols_with_closed_candles": self.symbols_with_closed_candles,
            "mark_snapshots": self.mark_snapshots,
            "data_errors": self.data_errors,
            "strategy_errors": self.strategy_errors,
            "ledger": self.ledger,
        }


class ShadowScanner:
    """Poll public Binance Futures data and advance one paper ledger cycle."""

    def __init__(
        self,
        config: AppConfig,
        store: ShadowStateStore,
        client: BinanceFuturesPublicClient | None = None,
        symbols: Iterable[str] | None = None,
        interval: str = "5m",
        kline_limit: int = 400,
        workers: int = 8,
    ):
        self.config = config
        self.store = store
        self.client = client or BinanceFuturesPublicClient()
        self._symbols = list(dict.fromkeys(symbols or []))
        self.interval = interval
        self.kline_limit = kline_limit
        self.workers = max(1, workers)
        self.strategy = build_strategy(config)
        self._candle_cache: dict[str, list[Candle]] = {}
        self._mark_cache: dict[str, list[Candle]] = {}

    def resolve_symbols(self) -> list[str]:
        if self._symbols:
            return self._symbols
        self._symbols = self.client.list_usdt_perpetual_symbols()
        return self._symbols

    @staticmethod
    def _closed_candles(candles: list[Candle], now_ms: int) -> list[Candle]:
        return [candle for candle in candles if candle.close_time_ms <= now_ms]

    def _interval_ms(self) -> int:
        if not self.interval.endswith("m"):
            raise ValueError("Shadow Scanner currently requires a minute interval")
        return int(self.interval[:-1]) * 60 * 1000

    @staticmethod
    def _merge_candles(
        existing: list[Candle],
        incoming: list[Candle],
        limit: int,
    ) -> list[Candle]:
        merged = {
            candle.open_time_ms: candle
            for candle in [*existing, *incoming]
        }
        return [merged[key] for key in sorted(merged)][-limit:]

    def _latest_signals(
        self,
        ledger: ShadowLedger,
        candles: list[Candle],
        mark: MarkSnapshot | None = None,
    ) -> list[SignalCandidate]:
        if not candles:
            return []
        latest_close_time = candles[-1].close_time_ms
        strategy_run = self.strategy.generate(candles)
        if (
            mark is not None
            and self.config.strategy.max_abs_funding_rate > 0
            and abs(mark.funding_rate) > self.config.strategy.max_abs_funding_rate
        ):
            return []
        if ledger.last_run_time_ms == 0:
            return [
                signal
                for signal in strategy_run.signals
                if signal.signal_time_ms == latest_close_time
            ]
        max_signal_age_ms = max(
            self.config.strategy.signal_interval_minutes * 2 * 60 * 1000,
            10 * 60 * 1000,
        )
        return [
            signal
            for signal in strategy_run.signals
            if signal.signal_time_ms > ledger.last_run_time_ms
            and signal.signal_time_ms <= latest_close_time
            and latest_close_time - signal.signal_time_ms <= max_signal_age_ms
        ]

    def _fetch_candle_batch(
        self,
        symbols: list[str],
    ) -> tuple[dict[str, list[Candle]], dict[str, str]]:
        cold = [symbol for symbol in symbols if symbol not in self._candle_cache]
        warm = [symbol for symbol in symbols if symbol in self._candle_cache]
        candles: dict[str, list[Candle]] = {}
        errors: dict[str, str] = {}
        if cold:
            batch = self.client.fetch_klines_bulk(
                cold,
                interval=self.interval,
                limit=self.kline_limit,
                workers=self.workers,
            )
            errors.update(batch.errors)
            for symbol, series in batch.candles.items():
                self._candle_cache[symbol] = self._merge_candles([], series, self.kline_limit)
        if warm:
            start_times = {
                symbol: self._candle_cache[symbol][-1].open_time_ms + self._interval_ms()
                for symbol in warm
                if self._candle_cache[symbol]
            }
            batch = self.client.fetch_klines_bulk(
                warm,
                interval=self.interval,
                limit=min(20, self.kline_limit),
                workers=self.workers,
                start_times_ms=start_times,
            )
            errors.update(batch.errors)
            for symbol, series in batch.candles.items():
                self._candle_cache[symbol] = self._merge_candles(
                    self._candle_cache[symbol],
                    series,
                    self.kline_limit,
                )
        for symbol in symbols:
            if symbol in self._candle_cache:
                candles[symbol] = self._candle_cache[symbol]
        return candles, errors

    def _fetch_mark_candles(
        self,
        symbols: set[str],
        now_ms: int,
    ) -> tuple[dict[str, list[Candle]], dict[str, str]]:
        result: dict[str, list[Candle]] = {}
        errors: dict[str, str] = {}
        for symbol in symbols:
            existing = self._mark_cache.get(symbol, [])
            try:
                if existing:
                    series = self.client.fetch_mark_price_klines(
                        symbol,
                        interval=self.interval,
                        limit=min(20, self.kline_limit),
                        start_time_ms=existing[-1].open_time_ms + self._interval_ms(),
                    )
                else:
                    series = self.client.fetch_mark_price_klines(
                        symbol,
                        interval=self.interval,
                        limit=self.kline_limit,
                    )
                self._mark_cache[symbol] = self._merge_candles(
                    existing,
                    series,
                    self.kline_limit,
                )
                result[symbol] = self._closed_candles(self._mark_cache[symbol], now_ms)
            except Exception as exc:
                errors[f"markKlines:{symbol}"] = str(exc)
        return result, errors

    def _funding_for_open_positions(
        self,
        ledger: ShadowLedger,
        now_ms: int,
    ) -> tuple[dict[str, list[FundingRate]], dict[str, str]]:
        rates: dict[str, list[FundingRate]] = {}
        errors: dict[str, str] = {}
        for symbol in sorted({position.symbol for position in ledger.positions.values()}):
            starts = [
                position.last_funding_time_ms
                for position in ledger.positions.values()
                if position.symbol == symbol
            ]
            start_time = min(starts) + 1 if starts else now_ms
            try:
                rates[symbol] = self.client.fetch_funding_rates(
                    symbol,
                    start_time_ms=start_time,
                    end_time_ms=now_ms,
                )
            except Exception as exc:
                errors[symbol] = str(exc)
        return rates, errors

    def scan_once(self, now_ms: int | None = None) -> ShadowScanResult:
        with self.store.lock():
            return self._scan_once(now_ms)

    def _scan_once(self, now_ms: int | None = None) -> ShadowScanResult:
        data_errors: dict[str, str] = {}
        if now_ms is not None:
            timestamp_ms = int(now_ms)
        else:
            try:
                timestamp_ms = self.client.fetch_server_time()
            except Exception as exc:
                timestamp_ms = int(time.time() * 1000)
                data_errors["serverTime"] = str(exc)
        ledger = self.store.load(self.config)
        symbols = self.resolve_symbols()
        strategy_errors: dict[str, str] = {}

        try:
            marks: dict[str, MarkSnapshot] = self.client.fetch_mark_snapshots(timestamp_ms)
        except Exception as exc:
            marks = {}
            data_errors["premiumIndex"] = str(exc)

        raw_by_symbol, batch_errors = self._fetch_candle_batch(symbols)
        data_errors.update(batch_errors)
        closed_by_symbol: dict[str, list[Candle]] = {}
        latest_candles: dict[str, Candle] = {}
        signals: list[SignalCandidate] = []
        for symbol, raw_candles in raw_by_symbol.items():
            closed = self._closed_candles(raw_candles, timestamp_ms)
            if not closed:
                data_errors[symbol] = "no closed candle available"
                continue
            closed_by_symbol[symbol] = closed
            latest_candles[symbol] = closed[-1]
            try:
                signals.extend(self._latest_signals(ledger, closed, marks.get(symbol)))
            except Exception as exc:
                strategy_errors[symbol] = str(exc)

        mark_candles_by_symbol, mark_errors = self._fetch_mark_candles(
            {position.symbol for position in ledger.positions.values()},
            timestamp_ms,
        )
        data_errors.update(mark_errors)

        funding_events, funding_errors = self._funding_for_open_positions(
            ledger,
            timestamp_ms,
        )
        for symbol, message in funding_errors.items():
            data_errors[f"funding:{symbol}"] = message

        ledger_result = ledger.apply_cycle(
            candles=latest_candles,
            marks=marks,
            signals=signals,
            funding_events=funding_events,
            position_candles=closed_by_symbol,
            trigger_candles=mark_candles_by_symbol,
            now_ms=timestamp_ms,
        )
        for key, message in {**data_errors, **strategy_errors}.items():
            ledger.run_errors.append(
                {
                    "timestamp_ms": timestamp_ms,
                    "source": key,
                    "message": message,
                }
            )
        if len(ledger.run_errors) > 10_000:
            del ledger.run_errors[: len(ledger.run_errors) - 10_000]
        self.store.save(ledger)
        try:
            sink = SupabaseResultSink.from_env()
            if sink is not None:
                sink.sync_ledger(ledger)
        except Exception as exc:
            ledger.run_errors.append(
                {
                    "timestamp_ms": timestamp_ms,
                    "source": "supabase_sink",
                    "message": str(exc),
                }
            )
            self.store.save(ledger)
        return ShadowScanResult(
            timestamp_ms=timestamp_ms,
            symbols_requested=len(symbols),
            symbols_with_klines=len(raw_by_symbol),
            symbols_with_closed_candles=len(closed_by_symbol),
            mark_snapshots=len(marks),
            data_errors=data_errors,
            strategy_errors=strategy_errors,
            ledger=ledger_result,
        )

    def run_forever(self, interval_seconds: int = 900) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        while True:
            result = self.scan_once()
            print(result.as_dict(), flush=True)
            interval_ms = interval_seconds * 1000
            now_ms = int(time.time() * 1000)
            next_ms = ((now_ms // interval_ms) + 1) * interval_ms + 2_000
            remaining = max(0.0, (next_ms - int(time.time() * 1000)) / 1000.0)
            while remaining > 0:
                time.sleep(min(remaining, 60.0))
                remaining = max(0.0, (next_ms - int(time.time() * 1000)) / 1000.0)


class DualShadowScanner:
    """Advance immediate and email-delay ledgers from one market-data snapshot."""

    def __init__(
        self,
        immediate_config: AppConfig,
        delayed_config: AppConfig,
        immediate_store,
        delayed_store,
        client: BinanceFuturesPublicClient,
        symbols: Iterable[str],
        interval: str = "5m",
        kline_limit: int = 400,
        workers: int = 8,
        email_sender=None,
    ):
        if (
            immediate_config.risk != delayed_config.risk
            or immediate_config.costs != delayed_config.costs
            or immediate_config.strategy != delayed_config.strategy
        ):
            raise ValueError("dual Shadow ledgers must share risk, cost, and strategy settings")
        self.immediate_config = immediate_config
        self.delayed_config = delayed_config
        self.immediate_store = immediate_store
        self.delayed_store = delayed_store
        self.email_sender = email_sender
        self.scanner = ShadowScanner(
            config=immediate_config,
            store=immediate_store,
            client=client,
            symbols=symbols,
            interval=interval,
            kline_limit=kline_limit,
            workers=workers,
        )

    @staticmethod
    def _current_signals(
        ledger: ShadowLedger,
        signals: list[SignalCandidate],
        latest_close_time: int,
        interval_minutes: int,
    ) -> list[SignalCandidate]:
        if ledger.last_run_time_ms == 0:
            return [
                signal for signal in signals
                if signal.signal_time_ms == latest_close_time
            ]
        max_age_ms = max(interval_minutes * 2 * 60 * 1000, 10 * 60 * 1000)
        return [
            signal for signal in signals
            if signal.signal_time_ms > ledger.last_run_time_ms
            and signal.signal_time_ms <= latest_close_time
            and latest_close_time - signal.signal_time_ms <= max_age_ms
        ]

    def scan_once(self, now_ms: int | None = None) -> dict[str, object]:
        with self.immediate_store.lock(), self.delayed_store.lock():
            timestamp_ms = int(now_ms or self.scanner.client.fetch_server_time())
            ledgers = {
                "immediate": self.immediate_store.load(self.immediate_config),
                "delayed": self.delayed_store.load(self.delayed_config),
            }
            data_errors: dict[str, str] = {}
            strategy_errors: dict[str, str] = {}
            symbols = self.scanner.resolve_symbols()
            try:
                marks = self.scanner.client.fetch_mark_snapshots(timestamp_ms)
            except Exception as exc:
                marks = {}
                data_errors["premiumIndex"] = str(exc)
            raw_by_symbol, batch_errors = self.scanner._fetch_candle_batch(symbols)
            data_errors.update(batch_errors)
            closed_by_symbol: dict[str, list[Candle]] = {}
            latest_candles: dict[str, Candle] = {}
            signal_sets = {name: [] for name in ledgers}
            for symbol, raw_candles in raw_by_symbol.items():
                closed = self.scanner._closed_candles(raw_candles, timestamp_ms)
                if not closed:
                    data_errors[symbol] = "no closed candle available"
                    continue
                closed_by_symbol[symbol] = closed
                latest_candles[symbol] = closed[-1]
                try:
                    mark = marks.get(symbol)
                    if (
                        mark is not None
                        and self.immediate_config.strategy.max_abs_funding_rate > 0
                        and abs(mark.funding_rate)
                        > self.immediate_config.strategy.max_abs_funding_rate
                    ):
                        continue
                    generated = self.scanner.strategy.generate(closed).signals
                    for name, ledger in ledgers.items():
                        signal_sets[name].extend(
                            self._current_signals(
                                ledger,
                                generated,
                                closed[-1].close_time_ms,
                                self.immediate_config.strategy.signal_interval_minutes,
                            )
                        )
                except Exception as exc:
                    strategy_errors[symbol] = str(exc)

            open_symbols = {
                position.symbol
                for ledger in ledgers.values()
                for position in ledger.positions.values()
            }
            mark_candles, mark_errors = self.scanner._fetch_mark_candles(
                open_symbols,
                timestamp_ms,
            )
            data_errors.update(mark_errors)
            funding_events: dict[str, list[FundingRate]] = {}
            for symbol in sorted(open_symbols):
                starts = [
                    position.last_funding_time_ms
                    for ledger in ledgers.values()
                    for position in ledger.positions.values()
                    if position.symbol == symbol
                ]
                try:
                    funding_events[symbol] = self.scanner.client.fetch_funding_rates(
                        symbol,
                        start_time_ms=min(starts) + 1,
                        end_time_ms=timestamp_ms,
                    )
                except Exception as exc:
                    data_errors[f"funding:{symbol}"] = str(exc)

            results: dict[str, object] = {}
            stores = {
                "immediate": self.immediate_store,
                "delayed": self.delayed_store,
            }
            for name, ledger in ledgers.items():
                results[name] = ledger.apply_cycle(
                    candles=latest_candles,
                    marks=marks,
                    signals=signal_sets[name],
                    funding_events=funding_events,
                    position_candles=closed_by_symbol,
                    trigger_candles=mark_candles,
                    now_ms=timestamp_ms,
                )
                for source, message in {**data_errors, **strategy_errors}.items():
                    ledger.run_errors.append(
                        {"timestamp_ms": timestamp_ms, "source": source, "message": message}
                    )
                if self.email_sender is not None:
                    results[name]["email_delivery"] = (
                        self.email_sender.deliver_pending(ledger, stores[name].save)
                    )
                stores[name].save(ledger)
                sink = getattr(stores[name], "sink", None)
                if sink is not None:
                    sink.sync_ledger(ledger)
            return {
                "timestamp_ms": timestamp_ms,
                "symbols_requested": len(symbols),
                "symbols_with_klines": len(raw_by_symbol),
                "symbols_with_closed_candles": len(closed_by_symbol),
                "data_errors": data_errors,
                "strategy_errors": strategy_errors,
                "ledgers": results,
            }
