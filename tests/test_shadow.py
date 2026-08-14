from __future__ import annotations

import unittest
from unittest.mock import patch

from cryptosignal_core.config import (
    AppConfig,
    CostConfig,
    NotificationConfig,
    RiskConfig,
    StrategyConfig,
)
from cryptosignal_core.gmail_sender import GmailSmtpSender
from cryptosignal_core.live import BinanceFuturesPublicClient, MarkSnapshot, RequestBudget
from cryptosignal_core.models import Candle, Direction, FundingRate, SignalCandidate
from cryptosignal_core.risk import risk_check
from cryptosignal_core.shadow import ShadowLedger, build_forward_report
from cryptosignal_core.supabase_sink import SupabaseResultSink


def make_candle(index: int, high: float, low: float, close: float = 100.0) -> Candle:
    opened = index * 300_000
    return Candle(
        symbol="TESTUSDT",
        open_time_ms=opened,
        close_time_ms=opened + 299_999,
        open=100.0,
        high=high,
        low=low,
        close=close,
        volume=100.0,
        quote_volume=10_000.0,
        trade_count=10,
    )


def make_signal(candle: Candle) -> SignalCandidate:
    return SignalCandidate(
        symbol="TESTUSDT",
        direction=Direction.LONG,
        signal_time_ms=candle.close_time_ms,
        entry_price=100.0,
        stop_price=95.0,
        take_profit_price=110.0,
        stop_distance=5.0,
        score=99.0,
        reason="fixture",
        entry_index=0,
        max_hold_bars=10,
        margin=100.0,
        leverage=2.0,
        notional=200.0,
        planned_loss=10.0,
    )


def make_mark(price: float = 100.0) -> MarkSnapshot:
    return MarkSnapshot(
        symbol="TESTUSDT",
        mark_price=price,
        funding_rate=0.001,
        next_funding_time_ms=0,
        observed_time_ms=0,
    )


class ShadowTests(unittest.TestCase):
    def test_gmail_sender_sends_only_formal_pending_items(self) -> None:
        class FakeSmtp:
            messages = []

            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def login(self, username, password):
                self.username = username

            def send_message(self, message):
                self.messages.append(message)

        config = AppConfig(
            notifications=NotificationConfig(
                mode="email",
                strategy_version="test-email",
                calibrated_tier="C",
                min_email_tier="C",
            )
        )
        ledger = ShadowLedger.fresh(config)
        candle = make_candle(0, high=101, low=99)
        ledger._queue_email(make_signal(candle), "C", candle.close_time_ms)
        ledger.email_outbox.append(
            {"status": "PENDING", "shadow": True, "subject": "shadow"}
        )
        sender = GmailSmtpSender(
            "sender@example.com",
            "app-password",
            "recipient@example.com",
            smtp_factory=FakeSmtp,
        )

        result = sender.deliver_pending(ledger)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(ledger.email_outbox[0]["status"], "SENT")
        self.assertEqual(ledger.email_outbox[1]["status"], "PENDING")
        self.assertEqual(len(FakeSmtp.messages), 1)
        self.assertIn("No order has been placed", FakeSmtp.messages[0].get_content())

    def test_gmail_sender_requires_credentials_when_enabled(self) -> None:
        with patch.dict("os.environ", {"CS_GMAIL_ENABLED": "1"}, clear=True):
            with self.assertRaises(ValueError):
                GmailSmtpSender.from_env()

    def test_immediate_shadow_enters_at_next_bar_open(self) -> None:
        config = AppConfig(
            costs=CostConfig(
                taker_fee_rate=0,
                slippage_rate=0,
                funding_buffer_rate_per_8h=0,
            ),
            strategy=StrategyConfig(reward_risk=2, max_hold_bars=10),
            notifications=NotificationConfig(defer_to_next_open=True),
        )
        ledger = ShadowLedger.fresh(config)
        signal_bar = make_candle(0, high=100, low=100)
        queued = ledger.apply_cycle(
            {"TESTUSDT": signal_bar},
            {"TESTUSDT": make_mark()},
            [make_signal(signal_bar)],
            position_candles={"TESTUSDT": [signal_bar]},
            now_ms=signal_bar.close_time_ms,
        )
        self.assertEqual(queued["signals_pending"], 1)
        self.assertEqual(len(ledger.positions), 0)

        entry_bar = make_candle(1, high=101, low=99)
        opened = ledger.apply_cycle(
            {"TESTUSDT": entry_bar},
            {"TESTUSDT": make_mark()},
            position_candles={"TESTUSDT": [entry_bar]},
            now_ms=entry_bar.close_time_ms,
        )
        self.assertEqual(opened["signals_accepted"], 1)
        self.assertEqual(next(iter(ledger.positions.values())).entry_time_ms, 300_000)

    def test_supabase_sink_rejects_other_projects(self) -> None:
        with self.assertRaises(ValueError):
            SupabaseResultSink("https://example.supabase.co", "service-role-test-key")

    def test_email_shadow_delays_entry_queues_once_and_reviews_close(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_positions=1),
            costs=CostConfig(
                taker_fee_rate=0,
                slippage_rate=0,
                funding_buffer_rate_per_8h=0,
            ),
            strategy=StrategyConfig(
                reward_risk=2,
                max_hold_bars=10,
                atr_multiplier=2,
            ),
            notifications=NotificationConfig(
                mode="shadow",
                strategy_version="test-v13",
                calibrated_tier="B",
                queue_shadow_b=True,
                entry_delay_bars=1,
                max_entry_deviation_atr=0.25,
            ),
        )
        ledger = ShadowLedger.fresh(config)
        first = make_candle(0, high=100, low=100)
        signal = make_signal(first)
        queued = ledger.apply_cycle(
            {"TESTUSDT": first},
            {"TESTUSDT": make_mark()},
            [signal],
            position_candles={"TESTUSDT": [first]},
            now_ms=first.close_time_ms,
        )
        self.assertEqual(queued["signals_pending"], 1)
        self.assertEqual(len(ledger.positions), 0)
        self.assertEqual(len(ledger.email_outbox), 1)
        self.assertTrue(ledger.email_outbox[0]["shadow"])
        self.assertEqual(ledger.email_outbox[0]["sender_display_name"], "Crypto Signal")

        entry = make_candle(2, high=111, low=99, close=110)
        closed = ledger.apply_cycle(
            {"TESTUSDT": entry},
            {"TESTUSDT": make_mark(110)},
            position_candles={"TESTUSDT": [entry]},
            now_ms=entry.close_time_ms,
        )
        self.assertEqual(closed["trades_closed"], 1)
        self.assertEqual(len(ledger.trade_reviews), 1)
        self.assertEqual(len(ledger.email_outbox), 1)
        report = build_forward_report(ledger)
        self.assertEqual(report["automatic_review"]["completed_reviews"], 1)

    def test_shadow_ledger_opens_deduplicates_and_closes(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_positions=1, daily_loss_limit=600),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(reward_risk=2, max_hold_bars=10),
        )
        ledger = ShadowLedger.fresh(config)
        first = make_candle(0, high=100, low=100)
        signal = make_signal(first)
        opened = ledger.apply_cycle(
            {"TESTUSDT": first},
            {"TESTUSDT": make_mark()},
            [signal],
            now_ms=first.close_time_ms,
        )
        self.assertEqual(opened["signals_accepted"], 1)
        self.assertEqual(len(ledger.positions), 1)

        duplicate = ledger.apply_cycle(
            {"TESTUSDT": first},
            {"TESTUSDT": make_mark()},
            [signal],
            now_ms=first.close_time_ms + 1,
        )
        self.assertEqual(duplicate["signals_accepted"], 0)
        self.assertEqual(len(ledger.signal_events), 1)

        second = make_candle(1, high=111, low=99, close=110)
        closed = ledger.apply_cycle(
            {"TESTUSDT": second},
            {"TESTUSDT": make_mark(110)},
            now_ms=second.close_time_ms,
        )
        self.assertEqual(closed["trades_closed"], 1)
        self.assertEqual(ledger.closed_trades[0].outcome, "TP")
        self.assertEqual(len(ledger.positions), 0)

    def test_shadow_ledger_applies_funding_once_and_serializes(self) -> None:
        config = AppConfig(
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(reward_risk=2, max_hold_bars=10),
        )
        ledger = ShadowLedger.fresh(config)
        first = make_candle(0, high=100, low=100)
        ledger.apply_cycle(
            {"TESTUSDT": first},
            {"TESTUSDT": make_mark()},
            [make_signal(first)],
            now_ms=first.close_time_ms,
        )
        funding = FundingRate("TESTUSDT", first.close_time_ms + 1, 0.001)
        second = make_candle(1, high=101, low=99)
        result = ledger.apply_cycle(
            {"TESTUSDT": second},
            {"TESTUSDT": make_mark()},
            funding_events={"TESTUSDT": [funding, funding]},
            now_ms=second.close_time_ms,
        )
        self.assertEqual(result["funding_events_applied"], 1)
        self.assertLess(ledger.positions[next(iter(ledger.positions))].realized_funding_pnl, 0)

        restored = ShadowLedger.from_dict(config, ledger.to_dict())
        self.assertEqual(restored.cycle_count, ledger.cycle_count)
        self.assertEqual(len(restored.positions), 1)
        self.assertEqual(build_forward_report(restored)["trades"]["open"], 1)

    def test_shadow_ledger_replays_all_bars_between_scans(self) -> None:
        config = AppConfig(
            risk=RiskConfig(max_positions=1),
            costs=CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            strategy=StrategyConfig(reward_risk=2, max_hold_bars=10),
        )
        ledger = ShadowLedger.fresh(config)
        first = make_candle(0, high=100, low=100)
        ledger.apply_cycle(
            {"TESTUSDT": first},
            {"TESTUSDT": make_mark()},
            [make_signal(first)],
            now_ms=first.close_time_ms,
        )
        stop_bar = make_candle(1, high=101, low=94)
        later_bar = make_candle(2, high=101, low=99)
        result = ledger.apply_cycle(
            {"TESTUSDT": later_bar},
            {"TESTUSDT": make_mark()},
            position_candles={"TESTUSDT": [stop_bar, later_bar]},
            now_ms=later_bar.close_time_ms,
        )
        self.assertEqual(result["trades_closed"], 1)
        self.assertEqual(ledger.closed_trades[0].exit_time_ms, stop_bar.close_time_ms)
        self.assertEqual(ledger.closed_trades[0].outcome, "SL")

    def test_binance_kline_parser_maps_markets_fields(self) -> None:
        candle = BinanceFuturesPublicClient.parse_kline(
            "BTCUSDT",
            [100, "10", "11", "9", "10.5", "20", 399, "210", 7, "0", "0", "0"],
        )
        self.assertEqual(candle.symbol, "BTCUSDT")
        self.assertEqual(candle.close_time_ms, 399)
        self.assertEqual(candle.trade_count, 7)

    def test_dynamic_leverage_keeps_stop_risk_inside_limit(self) -> None:
        decision = risk_check(
            100.0,
            90.0,
            RiskConfig(
                max_trade_loss=100.0,
                max_leverage=20.0,
                dynamic_leverage=True,
                liquidation_buffer_ratio=0.01,
            ),
            CostConfig(taker_fee_rate=0, slippage_rate=0, funding_buffer_rate_per_8h=0),
            max_hold_bars=10,
        )
        self.assertTrue(decision.accepted)
        self.assertLess(decision.leverage, 20.0)
        self.assertLessEqual(decision.planned_loss, 100.0 + 1e-9)

    def test_request_budget_accepts_weighted_requests(self) -> None:
        budget = RequestBudget(max_weight_per_minute=10)
        budget.reserve(5)
        budget.reserve(5)
        self.assertEqual(budget.max_weight_per_minute, 10)


if __name__ == "__main__":
    unittest.main()
