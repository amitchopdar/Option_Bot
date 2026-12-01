"""Telegram bot command polling for daily Kite token refresh and status checks."""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .notifier import Notifier, parse_chat_ids


def extract_request_token(text: str) -> Optional[str]:
    """
    Extract Zerodha `request_token` from either:
    - A full Kite redirect URL (pasted directly or after `/token `)
    - A plain token passed explicitly with `/token <request_token>`
    """
    cleaned = text.strip()
    if not cleaned:
        return None

    # Strip leading /token command if present
    had_token_cmd = False
    if cleaned.lower().startswith("/token"):
        had_token_cmd = True
        cleaned = cleaned[len("/token") :].strip()
        if not cleaned:
            return None

    # Look for URL or query string containing request_token=
    match = re.search(r"https?://\S+", cleaned)
    candidate_url = match.group(0) if match else cleaned

    if "request_token=" in candidate_url:
        parsed = urllib.parse.urlparse(candidate_url)
        query_source = parsed.query if parsed.query else candidate_url.split("?", 1)[-1]
        params = urllib.parse.parse_qs(query_source)
        tokens = params.get("request_token")
        if tokens and len(tokens[0].strip()) >= 10:
            return tokens[0].strip()
        # Fallback regex if partial query string pasted without '?'
        m = re.search(r"request_token=([A-Za-z0-9_-]{10,})", candidate_url)
        if m:
            return m.group(1)
        return None

    if had_token_cmd and re.fullmatch(r"[A-Za-z0-9_-]{10,}", cleaned):
        return cleaned

    return None


def update_env_key(env_path: Path, key: str, value: str) -> None:
    """Safely update or insert KEY=VALUE in a .env file preserving comments & permissions."""
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    replaced = False
    new_lines: List[str] = []
    prefix = f"{key}="
    for line in lines:
        if line.strip().startswith(prefix):
            new_lines.append(f"{key}={value}")
            replaced = True
        else:
            new_lines.append(line)

    if not replaced:
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


class TelegramCommandHandler:
    """
    Polls Telegram Bot API (`getUpdates`) strictly for the authorized `chat_id`
    and handles `/login`, `/status`, `/help`, `/token`, and pasted redirect URLs.
    """

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        notifier: Notifier,
        login_url_fn: Callable[[], str],
        token_refresh_fn: Callable[[str], str],
        status_fn: Callable[[], str],
        pause_fn: Optional[Callable[[], str]] = None,
        resume_fn: Optional[Callable[[], str]] = None,
        squareoff_fn: Optional[Callable[[], str]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        chat_list = parse_chat_ids(chat_id)
        self._allowed_chat_ids = set(chat_list)
        self._chat_id = chat_list[0] if chat_list else ""
        self._notifier = notifier
        self._login_url_fn = login_url_fn
        self._token_refresh_fn = token_refresh_fn
        self._status_fn = status_fn
        self._pause_fn = pause_fn
        self._resume_fn = resume_fn
        self._squareoff_fn = squareoff_fn
        self._log = logger or logging.getLogger("zerodha_bot.tg")
        self._offset: Optional[int] = None

    @property
    def enabled(self) -> bool:
        return bool(self._bot_token and self._allowed_chat_ids)

    def _fetch_updates(self, timeout_seconds: int = 0) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        params: Dict[str, Any] = {"timeout": max(0, int(timeout_seconds))}
        if self._offset is not None:
            params["offset"] = self._offset
        qs = urllib.parse.urlencode(params)
        url = f"https://api.telegram.org/bot{self._bot_token}/getUpdates?{qs}"
        try:
            with urllib.request.urlopen(url, timeout=max(5, timeout_seconds + 5)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                return []
            return list(data.get("result") or [])
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            self._log.debug("Telegram getUpdates failed: %s", exc)
            return []

    def process_updates(self, updates: Optional[List[Dict[str, Any]]] = None, timeout_seconds: int = 0) -> bool:
        """
        Process pending Telegram updates. Returns True if a Kite token was refreshed.
        """
        items = updates if updates is not None else self._fetch_updates(timeout_seconds=timeout_seconds)
        token_updated = False

        for upd in items:
            uid = int(upd.get("update_id") or 0)
            if self._offset is None or uid >= self._offset:
                self._offset = uid + 1

            msg = upd.get("message") or upd.get("edited_message")
            if not msg:
                continue
            sender_chat_id = str((msg.get("chat") or {}).get("id") or "")
            if sender_chat_id not in self._allowed_chat_ids:
                self._log.warning("Ignored unauthorized Telegram message from chat_id=%s", sender_chat_id)
                continue

            text = str(msg.get("text") or "").strip()
            if not text:
                continue

            if self._handle_message(text):
                token_updated = True

        return token_updated

    def _handle_message(self, text: str) -> bool:
        lower = text.lower().strip()

        if lower in {"/start", "/help"}:
            self._notifier.send(
                "OPTION-BOT HELP",
                "Commands:\n"
                "/login - Get Zerodha Kite login link\n"
                "/status - Show today's PnL, state & open positions\n"
                "/pause - Pause new entries (exits stay active)\n"
                "/resume - Resume new entries\n"
                "/squareoff - Force-close all open positions now\n"
                "Or paste the full Kite redirect URL directly here after login to refresh today's token.",
            )
            return False

        if lower == "/login":
            try:
                url = self._login_url_fn()
                self._notifier.send(
                    "ZERODHA LOGIN",
                    f"1. Tap to log in:\n{url}\n\n"
                    "2. After login (ignore browser 'can't be reached' error), copy the FULL URL from the address bar and paste it right here.",
                )
            except Exception as exc:
                self._notifier.send("LOGIN LINK ERROR", str(exc))
            return False

        if lower == "/status":
            try:
                self._notifier.send("OPTION-BOT STATUS", self._status_fn())
            except Exception as exc:
                self._notifier.send("STATUS ERROR", str(exc))
            return False

        if lower == "/pause" and self._pause_fn is not None:
            self._notifier.send("OPTION-BOT PAUSED", self._pause_fn())
            return False

        if lower == "/resume" and self._resume_fn is not None:
            self._notifier.send("OPTION-BOT RESUMED", self._resume_fn())
            return False

        if lower == "/squareoff" and self._squareoff_fn is not None:
            try:
                self._notifier.send("MANUAL SQUAREOFF", self._squareoff_fn())
            except Exception as exc:
                self._notifier.send("SQUAREOFF ERROR", str(exc))
            return False

        req_token = extract_request_token(text)
        if req_token is not None:
            try:
                reply = self._token_refresh_fn(req_token)
                self._notifier.send("KITE TOKEN UPDATED", reply)
                return True
            except Exception as exc:
                self._notifier.send(
                    "TOKEN REFRESH FAILED",
                    f"{exc}\n\nSend /login to get a fresh login link and paste the new redirect URL immediately.",
                )
                return False

        if lower.startswith("/token"):
            self._notifier.send(
                "INVALID TOKEN FORMAT",
                "Could not find request_token. Paste the full redirect URL from your browser (or /login for a new link).",
            )
        return False
