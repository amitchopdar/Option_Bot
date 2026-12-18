"""Technical indicators, session-anchored VWAP, volume surge, and golden crossover checks."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Optional, Sequence, Tuple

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


def top_most_ma_value(
    ema10: float,
    dema20: float,
    ema50: float,
    ema200: float,
) -> Tuple[float, str]:
    """Return `(highest_value, label)` across EMA(10), DEMA(20), EMA(50), EMA(200)."""
    candidates = (
        ("EMA10", float(ema10)),
        ("DEMA20", float(dema20)),
        ("EMA50", float(ema50)),
        ("EMA200", float(ema200)),
    )
    label, val = max(candidates, key=lambda item: item[1])
    return val, label


def check_15m_below_mas(
    closes: Sequence[float],
    ema10: Sequence[float],
    dema20: Sequence[float],
    ema50: Sequence[float],
    ema200: Sequence[float],
    end_exclusive: int,
    lookback_bars: int = 15,
    min_below_bars: int = 12,
    min_mas_below: int = 3,
    lows: Optional[Sequence[float]] = None,
) -> Tuple[bool, str]:
    """
    Verify either of two 15-minute prerequisites on closed 1m bars:
    Path 1 (Deep Base):
      - None of the last `lookback_bars` closed bars closed above the top-most MA.
      - At least `min_below_bars` of those bars closed below >= `min_mas_below` MAs.
    Path 2 (Shallow Pullback-Reversal, Option A):
      - Within the last `lookback_bars` closed bars, price fell from above the
        top-most MA to close strictly below it (ending at/below top-most MA before
        the breakout), while never touching the 3rd MA down from the top
        (`low > sorted_desc[2]` throughout the fall).
    """
    n = min(len(closes), len(ema10), len(dema20), len(ema50), len(ema200))
    if lows is not None:
        n = min(n, len(lows))
    end_idx = min(end_exclusive, n)
    start_idx = end_idx - lookback_bars
    if start_idx < 0 or lookback_bars <= 0:
        return False, f"15mHistory({end_idx}<{lookback_bars})"

    # Path 1: 12/15 deep base with zero bars above top-most MA
    above_top_indices: list[int] = []
    below_bars = 0
    for j in range(start_idx, end_idx):
        c = closes[j]
        mas = (ema10[j], dema20[j], ema50[j], ema200[j])
        top_ma = max(mas)
        if c > top_ma:
            above_top_indices.append(j)
        cnt_below = sum(1 for m in mas if c < m)
        if cnt_below >= min_mas_below:
            below_bars += 1

    if not above_top_indices and below_bars >= min_below_bars:
        return True, f"15mBaseOK({below_bars}/{lookback_bars})"

    # Path 2: Pullback-reversal from top within last `lookback_bars` closed bars (Option A)
    if above_top_indices:
        last_idx = end_idx - 1
        last_top = max(ema10[last_idx], dema20[last_idx], ema50[last_idx], ema200[last_idx])
        # Must currently be at/below top-most MA (actively reversing from below, not already above)
        if closes[last_idx] <= last_top:
            peak_idx = above_top_indices[-1]
            fall_start = peak_idx + 1
            if fall_start <= last_idx:
                closed_below_top = False
                touched_3rd_low = False
                for j in range(peak_idx, end_idx):
                    mas_desc = sorted(
                        (ema10[j], dema20[j], ema50[j], ema200[j]),
                        reverse=True,
                    )
                    top_ma = mas_desc[0]
                    third_ma_down = mas_desc[2]
                    bar_low = lows[j] if lows is not None else closes[j]
                    if bar_low <= third_ma_down:
                        touched_3rd_low = True
                        break
                    if j >= fall_start and closes[j] < top_ma:
                        closed_below_top = True
                if closed_below_top and not touched_3rd_low:
                    return True, f"15mPullbackRevOK(fall={end_idx - fall_start}m)"

        return False, f"15mAboveTopMA(bar={above_top_indices[-1]},c={closes[above_top_indices[-1]]:.2f})"

    return False, f"15mBelowMA({below_bars}/{lookback_bars}<{min_below_bars})"


def chandelier_stop_long(
    bars: Sequence[Bar1m],
    lookback: int = 14,
    atr_period: int = 14,
    atr_mult: float = 2.0,
    highest_price_override: Optional[float] = None,
    since_ts: Optional[datetime] = None,
) -> Optional[float]:
    """
    Compute long Chandelier trailing stop: Highest_High - atr_mult * ATR(atr_period).

    ATR(atr_period) uses full bar warmup; Highest_High is restricted to bars at/after
    `since_ts` (trade open time) so pre-entry highs never pull the stop above entry.
    """
    if len(bars) < atr_period or atr_period <= 0 or lookback <= 0:
        return None

    trs: list[float] = []
    for i, bar in enumerate(bars):
        if i == 0:
            tr = bar.high - bar.low
        else:
            prev_close = bars[i - 1].close
            tr = max(
                bar.high - bar.low,
                abs(bar.high - prev_close),
                abs(bar.low - prev_close),
            )
        trs.append(max(0.0, tr))

    atr_val = sum(trs[:atr_period]) / float(atr_period)
    for tr in trs[atr_period:]:
        atr_val = ((atr_val * (atr_period - 1)) + tr) / float(atr_period)

    if since_ts is not None:
        anchor = since_ts.replace(second=0, microsecond=0)
        since_bars = [b for b in bars if b.timestamp.replace(tzinfo=None) >= anchor.replace(tzinfo=None)]
        window = since_bars[-lookback:]
    else:
        window = bars[-lookback:]

    highest_high = max((b.high for b in window), default=0.0)
    if highest_price_override is not None and highest_price_override > highest_high:
        highest_high = highest_price_override
    if highest_high <= 0:
        return None
    return round(highest_high - atr_mult * atr_val, 2)
