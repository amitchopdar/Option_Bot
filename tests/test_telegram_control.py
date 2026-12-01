"""Tests for Telegram full-URL token refresh, .env updates, and authorization checks."""

from datetime import date, datetime
from pathlib import Path
from typing import List, Tuple

from zerodha_bot.bot import TradingBot
from zerodha_bot.config import BotConfig, DEFAULT_UNDERLYINGS, RiskConfig, StrategyConfig
from zerodha_bot.kite_adapter import SimulatedMarketFeed
from zerodha_bot.models import OptionQuote, OptionType, SignalDirection, TradeSignal
from zerodha_bot.notifier import Notifier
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
