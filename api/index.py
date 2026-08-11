from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen


PROJECT_REF = "jfvbikivtpfjgfsnggiz"


def _supabase_rows(table: str, select: str) -> list[dict[str, object]]:
    if not table.startswith("cs_"):
        raise ValueError("status API may only read cs_* tables")
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if url.rstrip("/") != f"https://{PROJECT_REF}.supabase.co" or not key:
        raise RuntimeError("Supabase server environment is not configured")
    query = urlencode({"select": select})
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
        if query.get("view") != ["status"]:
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
