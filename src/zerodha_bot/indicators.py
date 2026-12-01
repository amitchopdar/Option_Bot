"""Technical indicators, session-anchored VWAP, volume surge, and golden crossover checks."""

from __future__ import annotations

from datetime import date, time
from typing import Optional, Sequence

from .models import Bar1m


def ema_series(values: Sequence[float], period: int) -> list[float]:
    """Compute Exponential Moving Average series."""
    if not values or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    out: list[float] = [float(values[0])]
    for price in values[1:]:
        out.append(float(price) * k + out[-1] * (1.0 - k))
    return out


def dema_series(values: Sequence[float], period: int) -> list[float]:
    """Compute Double Exponential Moving Average (DEMA = 2 * EMA - EMA(EMA))."""
    if not values or period <= 0:
        return []
    ema1 = ema_series(values, period)
    ema2 = ema_series(ema1, period)
    return [2.0 * e1 - e2 for e1, e2 in zip(ema1, ema2)]


def rsi(values: Sequence[float], period: int = 14) -> Optional[float]:
    """Compute Wilder's RSI on closing prices."""
    if len(values) < period + 1 or period <= 0:
        return None

    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(d, 0.0) for d in deltas[:period]]
    losses = [abs(min(d, 0.0)) for d in deltas[:period]]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    for d in deltas[period:]:
        gain = max(d, 0.0)
        loss = abs(min(d, 0.0))
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def session_vwap(
    bars: Sequence[Bar1m],
    session_date: Optional[date] = None,
    market_open: time = time(9, 15),
) -> Optional[float]:
    """
    Compute intraday VWAP strictly from today's session bars (>= 09:15 IST).

    Prior-day bars used for EMA(200) warmup are excluded.
    """
    if not bars:
        return None
    target_date = session_date or bars[-1].timestamp.date()
    today_bars = [
        b
        for b in bars
        if b.timestamp.date() == target_date and b.timestamp.time() >= market_open
    ]
    if not today_bars:
        # Fallback if simulated/after-hours bars fall before 09:15 on the same date
        today_bars = [b for b in bars if b.timestamp.date() == target_date]
    if not today_bars:
        return None

    total_pv = 0.0
    total_vol = 0.0
    for bar in today_bars:
        typical = (bar.high + bar.low + bar.close) / 3.0
        vol = float(bar.volume)
        if vol > 0:
            total_pv += typical * vol
            total_vol += vol

    if total_vol <= 0:
        # Equal-weighted fallback only when feed provides zero volume
        return round(sum((b.high + b.low + b.close) / 3.0 for b in today_bars) / len(today_bars), 2)
    return round(total_pv / total_vol, 2)


def volume_sma(bars: Sequence[Bar1m], period: int = 20) -> Optional[float]:
    """Compute average volume over the previous `period` bars, excluding `bars[-1]`."""
    if len(bars) < period + 1 or period <= 0:
        return None
    window = bars[-(period + 1) : -1]
    return round(sum(b.volume for b in window) / float(period), 2)


def detect_any_golden_cross(
    ema10: Sequence[float],
    dema20: Sequence[float],
    ema50: Sequence[float],
    ema200: Sequence[float],
    lookback_bars: int = 2,
) -> Optional[str]:
    """
    Check the last `lookback_bars` closed bars for any 1 bullish crossover:
    - EMA(10) crossing above DEMA(20)
    - DEMA(20) crossing above EMA(50)
    - EMA(50) crossing above EMA(200)
    """
    n = min(len(ema10), len(dema20), len(ema50), len(ema200))
    if n < 2:
        return None

    pairs = (
        ("EMA10xDEMA20", ema10, dema20),
        ("DEMA20xEMA50", dema20, ema50),
        ("EMA50xEMA200", ema50, ema200),
    )
    start_idx = max(1, n - max(1, lookback_bars))
    for idx in range(n - 1, start_idx - 1, -1):
        for label, fast, slow in pairs:
            if fast[idx - 1] <= slow[idx - 1] and fast[idx] > slow[idx]:
                return label
    return None
