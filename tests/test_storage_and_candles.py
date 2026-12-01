"""Tests for SQLite WAL database, candle persistence, and 1m bar volume delta aggregation."""

from datetime import datetime
from pathlib import Path

from zerodha_bot.candle_aggregator import Candle1mAggregator
from zerodha_bot.models import Bar1m
from zerodha_bot.storage import BotStorage


def test_sqlite_wal_mode_and_candles_upsert(tmp_path: Path) -> None:
    db_file = tmp_path / "test_wal.sqlite"
    store = BotStorage(str(db_file))
    try:
        assert str(store.execute_pragma("journal_mode")).lower() == "wal"
        assert int(store.execute_pragma("busy_timeout")) == 5000

        bars = [
            Bar1m(datetime(2026, 12, 1, 9, 15), 100.0, 105.0, 99.0, 104.0, volume=1000, oi=5000),
            Bar1m(datetime(2026, 12, 1, 9, 16), 104.0, 106.0, 103.0, 105.5, volume=1500, oi=5200),
        ]
        store.upsert_candles_1m("NIFTY26DECFUT", "NFO", "FUTURES", bars)
        # Re-upsert same minute updates without duplicate
        store.upsert_candles_1m(
            "NIFTY26DECFUT",
            "NFO",
            "FUTURES",
            [Bar1m(datetime(2026, 12, 1, 9, 16), 104.0, 107.0, 103.0, 106.5, volume=1800, oi=5300)],
        )
        loaded = store.load_candles_1m("NIFTY26DECFUT", "NFO")
        assert len(loaded) == 2
        assert loaded[-1].close == 106.5
        assert loaded[-1].volume == 1800
    finally:
        store.close()


def test_candle_1m_aggregator_cumulative_volume_delta() -> None:
    agg = Candle1mAggregator()
    tok = 999001

    # Minute 10:05 starts at day_vol=1000
    assert agg.on_quote(tok, 100.0, 1000, 500, datetime(2026, 12, 1, 10, 5, 5)) is None
    assert agg.on_quote(tok, 103.0, 1400, 510, datetime(2026, 12, 1, 10, 5, 30)) is None
    assert agg.on_quote(tok, 101.5, 1900, 520, datetime(2026, 12, 1, 10, 5, 55)) is None

    # Minute 10:06 rolls over -> 10:05 finalizes with volume 1900 - 1000 = 900
    closed = agg.on_quote(tok, 102.0, 2100, 525, datetime(2026, 12, 1, 10, 6, 2))
    assert closed is not None
    assert closed.timestamp == datetime(2026, 12, 1, 10, 5)
    assert closed.open == 100.0
    assert closed.high == 103.0
    assert closed.low == 100.0
    assert closed.close == 101.5
    assert closed.volume == 900
    assert len(agg.get_closed_bars(tok)) == 1
