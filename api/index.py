from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen


PROJECT_REF = "jfvbikivtpfjgfsnggiz"


def _supabase_rows(
    table: str,
    select: str,
    *,
    order: str | None = None,
    limit: int | None = None,
) -> list[dict[str, object]]:
    if not table.startswith("cs_"):
        raise ValueError("status API may only read cs_* tables")
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if url.rstrip("/") != f"https://{PROJECT_REF}.supabase.co" or not key:
        raise RuntimeError("Supabase server environment is not configured")
    params: dict[str, str | int] = {"select": select}
    if order:
        params["order"] = order
    if limit is not None:
        params["limit"] = max(1, min(limit, 200))
    query = urlencode(params)
    request = Request(
        f"{url.rstrip('/')}/rest/v1/{table}?{query}",
        headers={"apikey": key, "authorization": f"Bearer {key}"},
    )
    with urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, list) else []


class handler(BaseHTTPRequestHandler):
    def _json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        view = query.get("view", [""])[0]
        if view not in {"status", "dashboard"}:
            self._json(
                200,
                {
                    "ok": True,
                    "service": "crypto-signal-shadow",
                    "mode": "dual-shadow",
                    "email_enabled": False,
                    "real_orders_enabled": False,
                },
            )
            return
        expected = os.environ.get("STATUS_SECRET", "")
        if not expected or self.headers.get("authorization") != f"Bearer {expected}":
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            if view == "dashboard":
                signals = _supabase_rows(
                    "cs_signals",
                    "signal_key,strategy_version,symbol,direction,signal_time,observed_time,score,tier,reference_entry,stop_price,take_profit_price,planned_loss,lifecycle_status,reason",
                    order="observed_time.desc",
                    limit=100,
                )
                emails = _supabase_rows(
                    "cs_email_outbox",
                    "id,idempotency_key,signal_key,strategy_version,recipient,subject,shadow,status,attempt_count,available_at,sent_at,last_error,created_at,updated_at",
                    order="created_at.desc",
                    limit=100,
                )
                trades = _supabase_rows(
                    "cs_paper_trades",
                    "signal_key,strategy_version,symbol,direction,entry_time,exit_time,entry_price,exit_price,stop_price,take_profit_price,outcome,net_pnl,r_multiple,fees,funding_pnl,slippage_cost,mfe_r,mae_r,bars_held,status,updated_at",
                    order="entry_time.desc",
                    limit=100,
                )
                reviews = _supabase_rows(
                    "cs_review_snapshots",
                    "id,strategy_version,period_type,period_key,trade_count,metrics,decision,reasons,generated_at",
                    order="generated_at.desc",
                    limit=30,
                )
                closed = [row for row in trades if row.get("status") == "closed"]
                net_pnl = sum(float(row.get("net_pnl") or 0) for row in closed)
                wins = sum(float(row.get("net_pnl") or 0) > 0 for row in closed)
                self._json(
                    200,
                    {
                        "ok": True,
                        "generated_at": datetime.now(timezone.utc).isoformat(),
                        "summary": {
                            "signals": len(signals),
                            "emails": len(emails),
                            "open_trades": sum(row.get("status") == "open" for row in trades),
                            "closed_trades": len(closed),
                            "net_pnl": round(net_pnl, 4),
                            "win_rate": round(wins / len(closed) * 100, 2) if closed else 0,
                        },
                        "signals": signals,
                        "emails": emails,
                        "trades": trades,
                        "reviews": reviews,
                    },
                )
                return
            versions = _supabase_rows(
                "cs_strategy_versions",
                "version,status,backtest_metrics,created_at",
            )
            ledgers = _supabase_rows(
                "cs_shadow_ledgers",
                "ledger_name,strategy_version,state,updated_at",
            )
            summaries = []
            for row in ledgers:
                state = row.get("state") if isinstance(row.get("state"), dict) else {}
                summaries.append(
                    {
                        "ledger_name": row.get("ledger_name"),
                        "strategy_version": row.get("strategy_version"),
                        "updated_at": row.get("updated_at"),
                        "last_run_time_ms": state.get("last_run_time_ms"),
                        "cycle_count": state.get("cycle_count", 0),
                        "open_positions": len(state.get("positions", {})),
                        "closed_trades": len(state.get("closed_trades", [])),
                        "pending_signals": len(state.get("pending_signals", {})),
                        "run_errors": len(state.get("run_errors", [])),
                    }
                )
            self._json(200, {"ok": True, "versions": versions, "ledgers": summaries})
        except Exception as exc:
            self._json(503, {"ok": False, "error": str(exc)})
