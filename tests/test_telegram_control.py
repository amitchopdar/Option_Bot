"""Tests for Telegram full-URL token refresh, .env updates, and authorization checks."""

import json
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, List, Tuple

import pytest

from zerodha_bot.bot import TradingBot
from zerodha_bot.config import (
    BotConfig,
    DEFAULT_UNDERLYINGS,
    RiskConfig,
    StrategyConfig,
    load_config,
)
from zerodha_bot.kite_adapter import KiteConnectClient, SimulatedMarketFeed
from zerodha_bot.models import OptionQuote, OptionType, SignalDirection, TradeSignal
from zerodha_bot.notifier import Notifier, TelegramNotifier, parse_chat_ids
from zerodha_bot.telegram_control import (
    TelegramCommandHandler,
    extract_request_token,
    update_env_key,
)


class _RecordingNotifier(Notifier):
    def __init__(self) -> None:
        self.messages: List[Tuple[str, str]] = []

    def send(self, title: str, message: str) -> bool:
        self.messages.append((title, message))
        return True


def test_extract_request_token_variants() -> None:
    full_url = "http://127.0.0.1:8000/?action=login&type=login&status=success&request_token=AbCdEf1234567890XyZ"
    assert extract_request_token(full_url) == "AbCdEf1234567890XyZ"
    assert extract_request_token(f"  /token {full_url}  ") == "AbCdEf1234567890XyZ"
    assert extract_request_token("/token PlainToken123456") == "PlainToken123456"
    assert extract_request_token("hello bot") is None
    assert extract_request_token("http://127.0.0.1:8000/?request_token=short") is None


def test_update_env_key_preserves_comments_and_replaces_in_place(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Comment\nKITE_API_KEY=mykey\nKITE_ACCESS_TOKEN=oldtoken\nUNDERLYINGS=NIFTY\n",
        encoding="utf-8",
    )
    update_env_key(env_file, "KITE_ACCESS_TOKEN", "new_daily_token_123")
    content = env_file.read_text(encoding="utf-8")
    assert "# Comment" in content
    assert "KITE_API_KEY=mykey" in content
    assert "KITE_ACCESS_TOKEN=new_daily_token_123" in content
    assert "oldtoken" not in content
    assert "UNDERLYINGS=NIFTY" in content

    update_env_key(env_file, "NEW_FLAG", "true")
    assert "NEW_FLAG=true" in env_file.read_text(encoding="utf-8")


def test_telegram_handler_auth_guard_and_full_url_refresh() -> None:
    notifier = _RecordingNotifier()
    refreshed: List[str] = []

    handler = TelegramCommandHandler(
        bot_token="bot_tok",
        chat_id="123456",
        notifier=notifier,
        login_url_fn=lambda: "https://kite.zerodha.com/connect/login?api_key=k&v=3",
        token_refresh_fn=lambda req_tok: (refreshed.append(req_tok) or f"Verified token={req_tok}"),
        status_fn=lambda: "Mode: paper | Open: 0",
    )

    # Unauthorized sender must be ignored
    updates = [
        {"update_id": 1, "message": {"chat": {"id": 999999}, "text": "/login"}},
        {"update_id": 2, "message": {"chat": {"id": 123456}, "text": "/login"}},
        {
            "update_id": 3,
            "message": {
                "chat": {"id": 123456},
                "text": "http://127.0.0.1:8000/?request_token=FreshToken987654321&action=login",
            },
        },
        {"update_id": 4, "message": {"chat": {"id": 123456}, "text": "/status"}},
    ]

    assert handler.process_updates(updates=updates) is True
    assert refreshed == ["FreshToken987654321"]
    titles = [t for t, _ in notifier.messages]
    assert titles == ["ZERODHA LOGIN", "KITE TOKEN UPDATED", "OPTION-BOT STATUS"]


def test_telegram_pause_resume_squareoff_trailing_and_eod_summary(tmp_path: Path) -> None:
    notifier = _RecordingNotifier()
    cfg = BotConfig(
        underlyings=["NIFTY"],
        respect_market_hours=True,
        db_path=str(tmp_path / "tg_bot.sqlite"),
        risk=RiskConfig(lots_per_trade=1, max_open_positions=1),
        strategy=StrategyConfig(trailing_trigger_pct=15.0, trailing_sl_offset_pct=10.0),
    )
    feed = SimulatedMarketFeed()
    bot = TradingBot(cfg, broker=feed, notifier=notifier)
    try:
        tg = TelegramCommandHandler(
            bot_token="bot_tok",
            chat_id="123456",
            notifier=notifier,
            login_url_fn=bot._get_login_url,
            token_refresh_fn=bot._refresh_kite_token_from_request,
            status_fn=bot._format_status,
            pause_fn=bot._pause_entries,
            resume_fn=bot._resume_entries,
            squareoff_fn=bot._squareoff_all_telegram,
        )

        # Test /pause and /resume
        tg.process_updates([{"update_id": 10, "message": {"chat": {"id": 123456}, "text": "/pause"}}])
        assert bot._paused is True
        assert bot._can_take_new_entries(datetime(2026, 12, 1, 10, 30)) is False

        tg.process_updates([{"update_id": 11, "message": {"chat": {"id": 123456}, "text": "/resume"}}])
        assert bot._paused is False
        assert bot._can_take_new_entries(datetime(2026, 12, 1, 10, 30)) is True

        # Open a paper position and test /squareoff
        spec = DEFAULT_UNDERLYINGS["NIFTY"]
        snap = feed.get_weekly_option_chain(spec, strikes_each_side=2)
        q = next(iter(snap.calls.values()))
        sig = TradeSignal(
            underlying="NIFTY",
            direction=SignalDirection.BULLISH_CE,
            option_type=OptionType.CE,
            contract=q,
            entry_price=q.ltp,
            stop_loss=round(q.ltp * 0.8, 2),
            target=round(q.ltp * 1.15, 2),
            confidence=0.9,
            reason="Test",
            timestamp=datetime(2026, 12, 1, 11, 0),
        )
        pos, _ = bot._execution.open_position(sig, 75, now=datetime(2026, 12, 1, 11, 0))
        bot._open_positions.append(pos)
        assert len(bot.open_positions) == 1

        tg.process_updates([{"update_id": 12, "message": {"chat": {"id": 123456}, "text": "/squareoff"}}])
        assert len(bot.open_positions) == 0

        # Must NOT send EOD summary before 15:41 IST (e.g. 15:38)
        bot.run_cycle(override_now=datetime(2026, 12, 1, 15, 38))
        assert "EOD SUMMARY 2026-12-01" not in [t for t, _ in notifier.messages]

        # Test EOD summary sent once at >= 15:41 IST after all positions are closed
        bot.run_cycle(override_now=datetime(2026, 12, 1, 15, 41))
        bot.run_cycle(override_now=datetime(2026, 12, 1, 15, 45))
        titles = [t for t, _ in notifier.messages]
        assert "OPTION-BOT PAUSED" in titles
        assert "OPTION-BOT RESUMED" in titles
        assert "MANUAL SQUAREOFF" in titles
        assert titles.count("EOD SUMMARY 2026-12-01") == 1
    finally:
        bot.close()


def test_24_7_morning_login_prompt_and_daily_instrument_cache_rollover(tmp_path: Path) -> None:
    """Verify 08:45 IST login prompt once/day while auth-blocked and daily NFO cache/OI reset."""

    class _ExpiredSessionBroker(SimulatedMarketFeed):
        def __init__(self) -> None:
            super().__init__()
            self.chain_calls = 0

        def validate_session(self) -> bool:
            return False

        def get_weekly_option_chain(self, spec: Any, strikes_each_side: int = 8):  # type: ignore[override]
            self.chain_calls += 1
            return super().get_weekly_option_chain(spec, strikes_each_side=strikes_each_side)

    class _FakeKite:
        def __init__(self) -> None:
            self.calls = 0

        def instruments(self, exchange: str) -> List[dict]:
            self.calls += 1
            return [{"tradingsymbol": "NIFTY26DEC24500CE", "exchange": exchange}]

    cfg = load_config(
        overrides={
            "BOT_MODE": "paper",
            "USE_SIMULATED_FEED": "false",
            "KITE_API_KEY": "test_api_key",
            "KITE_API_SECRET": "test_secret",
            "KITE_ACCESS_TOKEN": "expired_token",
            "TELEGRAM_BOT_TOKEN": "123456:fake_token",
            "TELEGRAM_CHAT_ID": "999999",
            "STATE_DB_PATH": str(tmp_path / "bot.db"),
            "LOG_DIR": str(tmp_path / "logs"),
        }
    )
    notifier = _RecordingNotifier()
    broker = _ExpiredSessionBroker()
    bot = TradingBot(
        config=cfg,
        broker=broker,
        notifier=notifier,
    )
    try:
        # Weekday at 08:45 IST: validates session, sees expired token, prompts once, blocks scans
        bot.run_cycle(override_now=datetime(2026, 12, 1, 8, 45))
        # During market hours on the same day while still unauthenticated: no duplicate prompt or scan
        bot.run_cycle(override_now=datetime(2026, 12, 1, 9, 25))

        morning_msgs = [msg for title, msg in notifier.messages if title == "MORNING LOGIN 2026-12-01"]
        assert len(morning_msgs) == 1
        assert "kite.zerodha.com/connect/login" in morning_msgs[0]
        assert bot._auth_blocked_today is True
        assert broker.chain_calls == 0
    finally:
        bot.close()

    # Daily instrument cache key + baseline OI rollover on KiteConnectClient
    fake_kite = _FakeKite()
    client = KiteConnectClient(
        api_key="test_api_key",
        access_token="valid_token",
        cache_dir=str(tmp_path / "cache"),
        kite_instance=fake_kite,
    )
    today = date.today()
    today_str = today.isoformat()
    client._baseline_oi["NIFTY:12345"] = 9999
    client._baseline_oi_date = today - timedelta(days=1)

    rows = client._load_instruments("NFO")
    assert len(rows) == 1
    assert fake_kite.calls == 1
    assert ("NFO", today_str) in client._instruments_by_exchange
    assert (tmp_path / "cache" / f"instruments_NFO_{today_str}.json").exists()
    assert client._baseline_oi == {}
    assert client._baseline_oi_date == today

    # Second call on the same day hits in-memory cache
    client._load_instruments("NFO")
    assert fake_kite.calls == 1


def test_multi_chat_id_broadcast_and_command_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify comma-separated TELEGRAM_CHAT_ID broadcasts alerts and authorizes all listed chats."""
    assert parse_chat_ids(" 111111 , -100222 , 111111 , ") == ["111111", "-100222"]
    assert parse_chat_ids(" , ") == []

    sent_chat_ids: List[str] = []

    class _FakeResp:
        status = 200

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResp:
        payload = json.loads(req.data.decode("utf-8"))  # type: ignore[union-attr]
        cid = str(payload["chat_id"])
        sent_chat_ids.append(cid)
        if cid == "bad_chat":
            raise urllib.error.URLError("chat blocked")
        return _FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    tn = TelegramNotifier("bot_tok", "111111, bad_chat, -100222")
    assert tn.enabled is True
    assert tn.send("ALERT", "Test broadcast") is True
    assert sent_chat_ids == ["111111", "bad_chat", "-100222"]

    rec = _RecordingNotifier()
    handler = TelegramCommandHandler(
        bot_token="bot_tok",
        chat_id="111111, -100222",
        notifier=rec,
        login_url_fn=lambda: "https://kite.example/login",
        token_refresh_fn=lambda tok: f"refreshed:{tok}",
        status_fn=lambda: "OK",
    )
    assert handler.enabled is True
    handler.process_updates(
        updates=[
            {"update_id": 1, "message": {"chat": {"id": 999999}, "text": "/status"}},
            {"update_id": 2, "message": {"chat": {"id": 111111}, "text": "/status"}},
            {"update_id": 3, "message": {"chat": {"id": -100222}, "text": "/login"}},
        ]
    )
    assert [title for title, _ in rec.messages] == ["OPTION-BOT STATUS", "ZERODHA LOGIN"]
