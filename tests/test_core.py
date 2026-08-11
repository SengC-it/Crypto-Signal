from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from cryptosignal_core.backtest import BacktestEngine
from cryptosignal_core.calibration import ScoreCalibrator
from cryptosignal_core.config import AppConfig, CostConfig, RiskConfig, StrategyConfig
from cryptosignal_core.data import (
    audit_data_root,
    load_kline_csv,
    load_kline_file,
    load_kline_series,
    validate_candles,
)
from cryptosignal_core.models import BacktestTrade, Candle, Direction, FundingRate, SignalCandidate
from cryptosignal_core.portfolio import PortfolioBacktestEngine
from cryptosignal_core.resample import resample_candles
from cryptosignal_core.risk import risk_check
from cryptosignal_core.funding import FundingSeries
from cryptosignal_core.search import build_variants
from cryptosignal_core.strategy import build_strategy


def candle(index: int, open_price: float, high: float, low: float, close: float) -> Candle:
    open_time = index * 300_000
    return Candle(
        symbol="TESTUSDT",
        open_time_ms=open_time,
        close_time_ms=open_time + 299_999,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=100.0,
        quote_volume=1000.0,
        trade_count=10,
    )


class CoreTests(unittest.TestCase):
    def test_resample_aggregates_ohlcv(self) -> None:
        source = [candle(index, 100 + index, 102 + index, 99 + index, 101 + index) for index in range(6)]
        result = resample_candles(source, 15)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].open, 100)
        self.assertEqual(result[0].high, 104)
        self.assertEqual(result[0].low, 99)
        self.assertEqual(result[0].close, 103)
        self.assertEqual(result[0].volume, 300)

    def test_risk_rejects_loss_above_100(self) -> None:
        risk = RiskConfig(max_trade_loss=100)
        costs = CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0)
        decision = risk_check(100, 94, risk, costs, max_hold_bars=1)
        self.assertFalse(decision.accepted)
        self.assertGreater(decision.planned_loss, 100)

    def test_backtest_uses_stop_when_same_bar_hits_stop_and_target(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_trade_loss=100),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(reward_risk=2, max_hold_bars=10),
        )
        candles = [
            candle(0, 100, 101, 99, 100),
            candle(1, 100, 111, 94, 105),
        ]
        signal = SignalCandidate(
            symbol="TESTUSDT",
            direction=Direction.LONG,
            signal_time_ms=candles[0].close_time_ms,
            entry_price=100,
            stop_price=95,
            take_profit_price=110,
            stop_distance=5,
            score=80,
            reason="test",
            entry_index=0,
            max_hold_bars=10,
            margin=100,
            leverage=2,
            notional=200,
            planned_loss=10,
        )
        report = BacktestEngine(config).run(candles, [signal])
        self.assertEqual(len(report.trades), 1)
        self.assertEqual(report.trades[0].outcome, "SL")

    def test_backtest_can_use_mark_price_for_stop_trigger(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_trade_loss=100),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(reward_risk=2, max_hold_bars=10),
        )
        candles = [
            candle(0, 100, 101, 99, 100),
            candle(1, 100, 101, 99, 100),
        ]
        mark = [
            candle(0, 100, 101, 99, 100),
            candle(1, 100, 101, 94, 100),
        ]
        signal = SignalCandidate(
            symbol="TESTUSDT",
            direction=Direction.LONG,
            signal_time_ms=candles[0].close_time_ms,
            entry_price=100,
            stop_price=95,
            take_profit_price=110,
            stop_distance=5,
            score=80,
            reason="test",
            entry_index=0,
            max_hold_bars=10,
            margin=100,
            leverage=2,
            notional=200,
            planned_loss=10,
        )
        report = BacktestEngine(config).run(candles, [signal], mark_candles=mark)
        self.assertEqual(report.trades[0].outcome, "SL")

    def test_backtest_moves_stop_to_break_even_on_next_bar(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_trade_loss=100),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(
                reward_risk=2,
                max_hold_bars=10,
                break_even_trigger_r=1.0,
            ),
        )
        candles = [
            candle(0, 100, 100, 100, 100),
            candle(1, 100, 106, 100, 105),
            candle(2, 100, 101, 99, 100),
        ]
        signal = SignalCandidate(
            symbol="TESTUSDT",
            direction=Direction.LONG,
            signal_time_ms=candles[0].close_time_ms,
            entry_price=100,
            stop_price=95,
            take_profit_price=110,
            stop_distance=5,
            score=80,
            reason="test",
            entry_index=0,
            max_hold_bars=10,
            margin=100,
            leverage=2,
            notional=200,
            planned_loss=10,
        )
        report = BacktestEngine(config).run(candles, [signal])
        self.assertEqual(report.trades[0].outcome, "BE")

    def test_backtest_partially_takes_profit_and_trails_remaining_position(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_trade_loss=100),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(
                reward_risk=2,
                max_hold_bars=10,
                partial_take_profit_r=1.0,
                partial_take_profit_fraction=0.5,
                trailing_activation_r=1.0,
                trailing_distance_r=1.0,
            ),
        )
        candles = [
            candle(0, 100, 100, 100, 100),
            candle(1, 100, 106, 100, 105),
            candle(2, 101, 103, 100, 102),
        ]
        signal = SignalCandidate(
            symbol="TESTUSDT",
            direction=Direction.LONG,
            signal_time_ms=candles[0].close_time_ms,
            entry_price=100,
            stop_price=95,
            take_profit_price=110,
            stop_distance=5,
            score=80,
            reason="test",
            entry_index=0,
            max_hold_bars=10,
            margin=100,
            leverage=2,
            notional=200,
            planned_loss=10,
        )
        report = BacktestEngine(config).run(candles, [signal])
        self.assertEqual(report.trades[0].outcome, "PARTIAL_TP_TRAIL")
        self.assertGreater(report.trades[0].raw_pnl, 0)

    def test_portfolio_enforces_position_limit(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_positions=2, daily_loss_limit=600),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
        )
        trades = [
            BacktestTrade(
                symbol=f"T{index}USDT",
                direction=Direction.LONG,
                signal_time_ms=0,
                entry_time_ms=0,
                exit_time_ms=300_000,
                entry_price=100,
                exit_price=99,
                stop_price=99,
                take_profit_price=102,
                outcome="SL",
                raw_pnl=-1,
                fees=0,
                funding_pnl=0,
                slippage_cost=0,
                net_pnl=-1,
                risk_unit=100,
                score=80,
            )
            for index in range(3)
        ]
        report = PortfolioBacktestEngine(config).run(trades)
        self.assertEqual(len(report.trades), 2)
        self.assertEqual(report.skipped_by_position_limit, 1)

    def test_portfolio_prefers_high_score_when_entries_share_timestamp(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_positions=1, daily_loss_limit=600),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
        )
        trades = [
            BacktestTrade(
                symbol="LOWUSDT",
                direction=Direction.LONG,
                signal_time_ms=0,
                entry_time_ms=0,
                exit_time_ms=300_000,
                entry_price=100,
                exit_price=99,
                stop_price=99,
                take_profit_price=102,
                outcome="SL",
                raw_pnl=-1,
                fees=0,
                funding_pnl=0,
                slippage_cost=0,
                net_pnl=-1,
                risk_unit=100,
                score=80,
            ),
            BacktestTrade(
                symbol="HIGHUSDT",
                direction=Direction.LONG,
                signal_time_ms=0,
                entry_time_ms=0,
                exit_time_ms=300_000,
                entry_price=100,
                exit_price=101,
                stop_price=99,
                take_profit_price=102,
                outcome="TP",
                raw_pnl=1,
                fees=0,
                funding_pnl=0,
                slippage_cost=0,
                net_pnl=1,
                risk_unit=100,
                score=95,
            ),
        ]
        report = PortfolioBacktestEngine(config).run(trades)
        self.assertEqual([trade.symbol for trade in report.trades], ["HIGHUSDT"])
        self.assertEqual(report.skipped_by_position_limit, 1)

    def test_funding_series_uses_rates_between_entry_and_exit(self) -> None:
        funding = FundingSeries(
            [
                FundingRate(symbol="TESTUSDT", funding_time_ms=100, rate=0.001),
                FundingRate(symbol="TESTUSDT", funding_time_ms=200, rate=-0.001),
            ]
        )
        self.assertAlmostEqual(
            funding.pnl_between(Direction.LONG, 1000, 100, 200),
            1.0,
        )

    def test_csv_loader_reads_binance_vision_shape(self) -> None:
        content = (
            "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
            "taker_buy_volume,taker_buy_quote_volume,ignore\n"
            "0,100,101,99,100.5,10,299999,1000,3,5,500,0\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "TESTUSDT-5m-2024-01.csv"
            path.write_text(content, encoding="utf-8")
            candles = load_kline_csv(path)
        self.assertEqual(candles[0].symbol, "TESTUSDT")
        self.assertEqual(candles[0].trade_count, 3)

    def test_zip_loader_reads_binance_vision_shape(self) -> None:
        content = (
            "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
            "taker_buy_volume,taker_buy_quote_volume,ignore\n"
            "0,100,101,99,100.5,10,299999,1000,3,5,500,0\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "TESTUSDT-5m-2024-01.zip"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("TESTUSDT-5m-2024-01.csv", content)
            candles = load_kline_file(path)
        self.assertEqual(candles[0].symbol, "TESTUSDT")
        self.assertEqual(candles[0].close, 100.5)

    def test_series_loader_merges_monthly_archives_and_audits_files(self) -> None:
        content = (
            "open_time,open,high,low,close,volume,close_time,quote_volume,count\n"
            "{open_time},{price},{high},{low},{close},10,{close_time},1000,3\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "raw" / "TESTUSDT" / "5m"
            target.mkdir(parents=True)
            for month, open_time, price in (
                ("2024-01", 0, 100),
                ("2024-02", 300_000, 101),
            ):
                csv_content = content.format(
                    open_time=open_time,
                    price=price,
                    high=price + 1,
                    low=price - 1,
                    close=price,
                    close_time=open_time + 299_999,
                )
                archive_path = target / f"TESTUSDT-5m-{month}.zip"
                with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr(f"TESTUSDT-5m-{month}.csv", csv_content)
            (target / "TESTUSDT-5m-2024-01.zip.CHECKSUM").write_text("ignored", encoding="utf-8")

            candles = load_kline_series(root, "TESTUSDT", "5m")
            audit = audit_data_root(root)

        self.assertEqual(len(candles), 2)
        self.assertEqual(audit.interval_file_counts, {"5m": 2})
        self.assertTrue(validate_candles(candles, expected_interval_minutes=5).valid)

    def test_score_calibrator_returns_probability(self) -> None:
        trades = [
            BacktestTrade(
                symbol="TESTUSDT",
                direction=Direction.LONG,
                signal_time_ms=index,
                entry_time_ms=index,
                exit_time_ms=index + 1,
                entry_price=100,
                exit_price=102 if index % 2 == 0 else 99,
                stop_price=99,
                take_profit_price=102,
                outcome="TP" if index % 2 == 0 else "SL",
                raw_pnl=1 if index % 2 == 0 else -1,
                fees=0,
                funding_pnl=0,
                slippage_cost=0,
                net_pnl=1 if index % 2 == 0 else -1,
                risk_unit=1,
                score=80,
            )
            for index in range(30)
        ]
        calibrator = ScoreCalibrator(min_samples=30, min_a_probability=0.4, min_a_expectancy_r=0)
        buckets = calibrator.fit(trades)
        self.assertEqual(len(buckets), 1)
        self.assertAlmostEqual(calibrator.probability(80), 0.5)

    def test_strategy_search_includes_baseline_and_applies_overrides(self) -> None:
        config = AppConfig()
        variants = build_variants(config, max_variants=4, seed=7)
        self.assertEqual(len(variants), 4)
        self.assertTrue(variants[0].name.startswith("baseline-"))
        applied = variants[1].apply(config)
        self.assertIn(applied.strategy.min_score, (80.0, 90.0, 95.0))

    def test_trend_pullback_strategy_mode_is_available(self) -> None:
        config = AppConfig(strategy=StrategyConfig(mode="trend_pullback"))
        self.assertEqual(type(build_strategy(config)).__name__, "TrendPullbackStrategy")


if __name__ == "__main__":
    unittest.main()
