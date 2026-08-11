from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from .config import AppConfig
from .shadow import ShadowLedger, build_forward_report


EXPECTED_PROJECT_REF = "jfvbikivtpfjgfsnggiz"


def _iso(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat()


class SupabaseResultSink:
    """Server-side-only result sink restricted to this project's cs_* tables."""

    def __init__(self, url: str, service_role_key: str, timeout_seconds: int = 20):
        hostname = (urlparse(url).hostname or "").lower()
        if hostname != f"{EXPECTED_PROJECT_REF}.supabase.co":
            raise ValueError("SUPABASE_URL does not match the locked CryptoSignal project")
        if not service_role_key:
            raise ValueError("SUPABASE_SERVICE_ROLE_KEY is required")
        self.url = url.rstrip("/")
        self.key = service_role_key
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_env(cls) -> "SupabaseResultSink | None":
        if os.environ.get("CS_SUPABASE_SYNC") != "1":
            return None
        return cls(
            os.environ.get("SUPABASE_URL", ""),
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""),
        )

    def _upsert(
        self,
        table: str,
        rows: list[dict[str, object]],
        on_conflict: str,
    ) -> None:
        if not table.startswith("cs_"):
            raise ValueError("CryptoSignal sink may only write cs_* tables")
        if not rows:
            return
        query = urlencode({"on_conflict": on_conflict})
        request = Request(
            f"{self.url}/rest/v1/{table}?{query}",
            data=json.dumps(rows, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "apikey": self.key,
                "authorization": f"Bearer {self.key}",
                "content-type": "application/json",
                "prefer": "resolution=merge-duplicates,return=minimal",
            },
        )
        with urlopen(request, timeout=self.timeout_seconds) as response:
            if response.status >= 300:
                raise RuntimeError(f"Supabase upsert failed for {table}: {response.status}")

    def sync_ledger(self, ledger: ShadowLedger) -> None:
        version = ledger.config.notifications.strategy_version
        report = build_forward_report(ledger, ledger.last_run_time_ms)
        self._upsert(
            "cs_strategy_versions",
            [{
                "version": version,
                "config": asdict(ledger.config),
                "status": "shadow",
            }],
            "version",
        )
        self._upsert(
            "cs_scan_runs",
            [{
                "strategy_version": version,
                "started_at": _iso(ledger.last_run_time_ms),
                "finished_at": _iso(ledger.last_run_time_ms),
                "signals_seen": len(ledger.signal_events),
                "status": "completed",
                "errors": ledger.run_errors[-100:],
                "metrics": report["state"],
            }],
            "strategy_version,started_at",
        )
        signals = []
        known_keys: set[str] = set()
        closed_keys = {
            f"{trade.symbol}:{trade.direction.value}:{trade.signal_time_ms}"
            for trade in ledger.closed_trades
        }
        for event in ledger.signal_events:
            key = str(event["signal_key"])
            known_keys.add(key)
            reason = str(event.get("reason", "suppressed"))
            lifecycle = (
                "closed" if key in closed_keys
                else "open" if event.get("accepted")
                else "pending_entry" if reason == "pending_entry"
                else "expired" if reason == "entry_expired"
                else "suppressed"
            )
            signals.append({
                "signal_key": key,
                "strategy_version": version,
                "symbol": event["symbol"],
                "direction": event["direction"],
                "signal_time": _iso(int(event["signal_time_ms"])),
                "observed_time": _iso(int(event["observed_time_ms"])),
                "score": event["score"],
                "tier": event["tier"],
                "reference_entry": event["entry_price"],
                "stop_price": event["stop_price"],
                "take_profit_price": event["take_profit_price"],
                "planned_loss": event["planned_loss"],
                "lifecycle_status": lifecycle,
                "reason": reason,
                "payload": event,
                "updated_at": _iso(ledger.last_run_time_ms),
            })
        self._upsert("cs_signals", signals, "signal_key")
        signal_events = [
            {
                "signal_key": event["signal_key"],
                "event_type": "signal_observed",
                "event_time": _iso(int(event["observed_time_ms"])),
                "payload": event,
            }
            for event in ledger.signal_events
        ]
        self._upsert(
            "cs_signal_events",
            signal_events,
            "signal_key,event_type,event_time",
        )

        trades = [
            {
                "signal_key": key,
                "strategy_version": version,
                "symbol": position.symbol,
                "direction": position.direction.value,
                "entry_time": _iso(position.entry_time_ms),
                "entry_price": position.entry_price,
                "stop_price": position.stop_price,
                "take_profit_price": position.take_profit_price,
                "fees": position.entry_fee,
                "funding_pnl": position.realized_funding_pnl,
                "slippage_cost": position.entry_slippage_cost,
                "bars_held": max(
                    0,
                    (position.last_bar_open_time_ms - position.entry_time_ms)
                    // 300_000,
                ),
                "status": "open",
                "updated_at": _iso(ledger.last_run_time_ms),
            }
            for key, position in ledger.positions.items()
            if key in known_keys
        ]
        for trade in ledger.closed_trades:
            key = f"{trade.symbol}:{trade.direction.value}:{trade.signal_time_ms}"
            if key not in known_keys:
                continue
            trades.append({
                "signal_key": key,
                "strategy_version": version,
                "symbol": trade.symbol,
                "direction": trade.direction.value,
                "entry_time": _iso(trade.entry_time_ms),
                "exit_time": _iso(trade.exit_time_ms),
                "entry_price": trade.entry_price,
                "exit_price": trade.exit_price,
                "stop_price": trade.stop_price,
                "take_profit_price": trade.take_profit_price,
                "outcome": trade.outcome,
                "net_pnl": trade.net_pnl,
                "r_multiple": trade.r_multiple,
                "fees": trade.fees,
                "funding_pnl": trade.funding_pnl,
                "slippage_cost": trade.slippage_cost,
                "mfe_r": trade.mfe_r,
                "mae_r": trade.mae_r,
                "bars_held": trade.bars_held,
                "status": "closed",
                "updated_at": _iso(ledger.last_run_time_ms),
            })
        self._upsert("cs_paper_trades", trades, "signal_key")

        outbox = [
            {
                "idempotency_key": item["idempotency_key"],
                "signal_key": item["signal_key"],
                "strategy_version": version,
                "subject": item["subject"],
                "payload": item["payload"],
                "shadow": item["shadow"],
                "status": str(item["status"]).lower(),
                "created_at": _iso(int(item["created_at_ms"])),
            }
            for item in ledger.email_outbox
            if item.get("signal_key") in known_keys
        ]
        self._upsert("cs_email_outbox", outbox, "idempotency_key")

        last_exit = ledger.closed_trades[-1].exit_time_ms if ledger.closed_trades else 0
        snapshots = []
        for size, metrics in report["automatic_review"]["rolling_trade_windows"].items():
            snapshots.append({
                "strategy_version": version,
                "period_type": "trade_window",
                "period_key": f"last-{size}-{last_exit}",
                "trade_count": metrics["sample_trades"],
                "metrics": metrics,
                "decision": "pause_new_signals"
                if report["automatic_review"]["circuit_breaker"]["reasons"]
                else "continue_shadow",
                "reasons": report["automatic_review"]["circuit_breaker"]["reasons"],
            })
        self._upsert(
            "cs_review_snapshots",
            snapshots,
            "strategy_version,period_type,period_key",
        )


class SupabaseShadowStateStore:
    """Persistent ShadowLedger state for ephemeral CI/serverless runners."""

    def __init__(self, ledger_name: str, sink: SupabaseResultSink):
        if not ledger_name or not all(
            character.isalnum() or character in "-_" for character in ledger_name
        ):
            raise ValueError("ledger_name contains unsupported characters")
        self.ledger_name = ledger_name
        self.sink = sink

    @classmethod
    def from_env(cls, ledger_name: str) -> "SupabaseShadowStateStore":
        sink = SupabaseResultSink(
            os.environ.get("SUPABASE_URL", ""),
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""),
        )
        return cls(ledger_name, sink)

    @contextmanager
    def lock(self, stale_after_seconds: int = 3600):
        del stale_after_seconds
        yield

    def load(self, config: AppConfig) -> ShadowLedger:
        query = urlencode(
            {
                "ledger_name": f"eq.{self.ledger_name}",
                "select": "state",
                "limit": "1",
            }
        )
        request = Request(
            f"{self.sink.url}/rest/v1/cs_shadow_ledgers?{query}",
            headers={
                "apikey": self.sink.key,
                "authorization": f"Bearer {self.sink.key}",
            },
        )
        with urlopen(request, timeout=self.sink.timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not payload:
            return ShadowLedger.fresh(config)
        state = payload[0].get("state")
        if not isinstance(state, dict):
            raise ValueError("Supabase shadow ledger state must be a JSON object")
        return ShadowLedger.from_dict(config, state)

    def save(self, ledger: ShadowLedger) -> None:
        self.sink._upsert(
            "cs_shadow_ledgers",
            [{
                "ledger_name": self.ledger_name,
                "strategy_version": ledger.config.notifications.strategy_version,
                "state": ledger.to_dict(),
                "updated_at": _iso(ledger.last_run_time_ms),
            }],
            "ledger_name",
        )
