"""Fail-safe notification interface and Telegram Bot API sender."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import List


def parse_chat_ids(raw_chat_ids: str) -> List[str]:
    """Parse one or more comma-separated Telegram chat IDs, preserving order without duplicates."""
    seen: set[str] = set()
    parsed: List[str] = []
    for part in raw_chat_ids.split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            parsed.append(cleaned)
    return parsed


class Notifier(ABC):
    """Abstract alert sender for trade, risk, and error events."""

    @abstractmethod
    def send(self, title: str, message: str) -> bool:
        """Send an alert notification without raising on delivery errors."""


class NullNotifier(Notifier):
    """No-op notifier used when alerts are unconfigured or during unit tests."""

    def send(self, title: str, message: str) -> bool:
        return True


class TelegramNotifier(Notifier):
    """Lightweight Telegram Bot API notifier using stdlib urllib (zero extra deps)."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_seconds: float = 5.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_ids: List[str] = parse_chat_ids(chat_id)
        self._chat_id = self._chat_ids[0] if self._chat_ids else ""
        self._timeout = timeout_seconds
        self._log = logger or logging.getLogger("zerodha_bot.notifier")

    @property
    def enabled(self) -> bool:
        return bool(self._bot_token and self._chat_ids)

    def _send_to_chat(self, target_chat_id: str, title: str, message: str) -> bool:
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": target_chat_id,
                "text": f"[{title}]\n{message}",
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self._log.warning("Telegram alert delivery failed (chat_id=%s): %s", target_chat_id, exc)
            return False

    def send(self, title: str, message: str) -> bool:
        if not self.enabled:
            return False
        delivered = False
        for target_chat_id in self._chat_ids:
            if self._send_to_chat(target_chat_id, title, message):
                delivered = True
        return delivered
