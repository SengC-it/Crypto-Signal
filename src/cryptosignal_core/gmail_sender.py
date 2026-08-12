from __future__ import annotations

from email.message import EmailMessage
import os
import smtplib
from typing import Callable

from .shadow import ShadowLedger


class GmailSmtpSender:
    def __init__(
        self,
        username: str,
        app_password: str,
        recipient: str | None = None,
        smtp_factory: Callable[..., object] = smtplib.SMTP_SSL,
    ):
        self.username = username
        self.app_password = app_password
        self.recipient = recipient or username
        self.smtp_factory = smtp_factory

    @classmethod
    def from_env(cls) -> GmailSmtpSender | None:
        if os.getenv("CS_GMAIL_ENABLED", "").strip().lower() not in {
            "1",
            "true",
            "yes",
        }:
            return None
        username = os.getenv("GMAIL_SMTP_USERNAME", "").strip()
        app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
        recipient = os.getenv("GMAIL_TO", "").strip() or username
        if not username or not app_password:
            raise ValueError(
                "GMAIL_SMTP_USERNAME and GMAIL_APP_PASSWORD are required "
                "when CS_GMAIL_ENABLED=1"
            )
        return cls(username, app_password, recipient)

    @staticmethod
    def _body(item: dict[str, object]) -> str:
        payload = item.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}
        return "\n".join(
            [
                "CryptoSignal manual review alert",
                "",
                f"Strategy: {item.get('strategy_version', '')}",
                f"Symbol: {payload.get('symbol', '')}",
                f"Direction: {payload.get('direction', '')}",
                f"Score: {payload.get('score', '')}",
                f"Reference entry: {payload.get('reference_entry', '')}",
                f"Stop: {payload.get('stop_price', '')}",
                f"Take profit: {payload.get('take_profit_price', '')}",
                f"Planned maximum loss: {payload.get('planned_loss', '')} USDT",
                f"Valid for: {payload.get('valid_for_bars', '')} x 5m bars",
                "",
                "Manual decision only. No order has been placed by CryptoSignal.",
            ]
        )

    def deliver_pending(
        self,
        ledger: ShadowLedger,
        persist: Callable[[ShadowLedger], None] | None = None,
    ) -> dict[str, object]:
        sent = 0
        failed = 0
        errors: list[str] = []
        for item in ledger.email_outbox:
            if item.get("status") != "PENDING" or bool(item.get("shadow")):
                continue
            message = EmailMessage()
            message["From"] = (
                f"{item.get('sender_display_name', 'Crypto Signal')} "
                f"<{self.username}>"
            )
            message["To"] = self.recipient
            message["Subject"] = str(item.get("subject", "CryptoSignal alert"))
            message.set_content(self._body(item))
            item["status"] = "SENDING"
            if persist is not None:
                persist(ledger)
            try:
                with self.smtp_factory("smtp.gmail.com", 465, timeout=20) as smtp:
                    smtp.login(self.username, self.app_password)
                    smtp.send_message(message)
                item["status"] = "SENT"
                item["recipient"] = self.recipient
                item["attempt_count"] = int(item.get("attempt_count", 0)) + 1
                item["last_error"] = None
                sent += 1
            except Exception as exc:
                item["status"] = "PENDING"
                item["attempt_count"] = int(item.get("attempt_count", 0)) + 1
                item["last_error"] = str(exc)
                failed += 1
                errors.append(str(exc))
            if persist is not None:
                persist(ledger)
        return {"sent": sent, "failed": failed, "errors": errors}
