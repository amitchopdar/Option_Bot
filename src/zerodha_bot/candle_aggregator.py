"""Live 1-minute candle aggregator with cumulative day-volume delta handling."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Sequence

from .models import Bar1m


@dataclass
class _InstrumentBuffer:
    closed_bars: List[Bar1m]
    forming_bar: Optional[Bar1m] = None
    day_vol_at_min_start: int = 0
    last_day_vol: int = 0
    warmed_up: bool = False


class Candle1mAggregator:
    """Builds closed 1-minute OHLCV candles from multi-day backfill and live quotes/ticks."""

    def __init__(self, max_bars: int = 320) -> None:
        self._max_bars = max_bars
        self._buffers: Dict[int, _InstrumentBuffer] = {}

    def is_warmed_up(self, instrument_token: int) -> bool:
        buf = self._buffers.get(instrument_token)
        return bool(buf and buf.warmed_up)

    def seed_history(self, instrument_token: int, bars: Sequence[Bar1m]) -> None:
        """Seed multi-day 1m historical bars (deduplicated and sorted chronologically)."""
        buf = self._buffers.setdefault(instrument_token, _InstrumentBuffer(closed_bars=[]))
        by_ts: Dict[datetime, Bar1m] = {
            b.timestamp.replace(second=0, microsecond=0): Bar1m(
                timestamp=b.timestamp.replace(second=0, microsecond=0),
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=int(b.volume),
                oi=int(b.oi),
            )
            for b in buf.closed_bars
        }
        for b in bars:
            ts = b.timestamp.replace(second=0, microsecond=0)
            by_ts[ts] = Bar1m(
                timestamp=ts,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=int(b.volume),
                oi=int(b.oi),
            )
        ordered = [by_ts[k] for k in sorted(by_ts.keys())]
        if len(ordered) > self._max_bars:
            ordered = ordered[-self._max_bars :]
        buf.closed_bars = ordered
        buf.warmed_up = True

    def on_quote(
        self,
        instrument_token: int,
        price: float,
        day_volume: int,
        oi: int,
        ts: datetime,
    ) -> Optional[Bar1m]:
        """
        Update the forming 1-minute bar from a quote/tick with cumulative day volume.

        Returns the newly finalized bar if a minute boundary just rolled over.
        """
        if price <= 0:
            return None

        buf = self._buffers.setdefault(instrument_token, _InstrumentBuffer(closed_bars=[]))
        bucket = ts.replace(second=0, microsecond=0)

        # Handle day-volume reset at start of new trading session.
        if day_volume < buf.last_day_vol:
            buf.day_vol_at_min_start = 0
            buf.last_day_vol = 0

        finalized: Optional[Bar1m] = None

        if buf.forming_bar is None:
            buf.day_vol_at_min_start = day_volume
            buf.last_day_vol = day_volume
            buf.forming_bar = Bar1m(
                timestamp=bucket,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=0,
                oi=oi,
            )
            return None

        if bucket > buf.forming_bar.timestamp:
            # Close previous forming bar.
            finalized = buf.forming_bar
            if not buf.closed_bars or buf.closed_bars[-1].timestamp < finalized.timestamp:
                buf.closed_bars.append(finalized)
            elif buf.closed_bars[-1].timestamp == finalized.timestamp:
                buf.closed_bars[-1] = finalized
            if len(buf.closed_bars) > self._max_bars:
                del buf.closed_bars[: len(buf.closed_bars) - self._max_bars]

            buf.day_vol_at_min_start = buf.last_day_vol
            bar_vol = max(0, day_volume - buf.day_vol_at_min_start)
            buf.last_day_vol = day_volume
            buf.forming_bar = Bar1m(
                timestamp=bucket,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=bar_vol,
                oi=oi,
            )
            return finalized

        if bucket == buf.forming_bar.timestamp:
            cur = buf.forming_bar
            bar_vol = max(0, day_volume - buf.day_vol_at_min_start)
            buf.last_day_vol = max(buf.last_day_vol, day_volume)
            buf.forming_bar = Bar1m(
                timestamp=bucket,
                open=cur.open,
                high=max(cur.high, price),
                low=min(cur.low, price),
                close=price,
                volume=bar_vol,
                oi=oi,
            )
        return None

    def get_closed_bars(self, instrument_token: int, limit: int = 260) -> List[Bar1m]:
        buf = self._buffers.get(instrument_token)
        if not buf:
            return []
        return list(buf.closed_bars[-limit:])
