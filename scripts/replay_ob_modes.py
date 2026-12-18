"""Offline 5-minute Nifty Spot/Futures replay comparing OB_MODE=OFF, FILTER_ONLY, and CONFLUENCE."""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from zerodha_bot.config import VolumetricOBConfig
from zerodha_bot.indicators import dema_series, ema_series
from zerodha_bot.models import Bar5m, SignalDirection
from zerodha_bot.volumetric_order_blocks import (
    IST,
    VolumetricOrderBlockEngine,
    align_spot_and_futures_5m,
    normalize_ohlcv_bars,
)


@dataclass
class ReplaySummary:
    ob_mode: str
    total_trades: int
    filtered_trades: int
    wins: int
    losses: int
    win_rate_pct: float
    total_points: float
    avg_points_per_trade: float
    max_drawdown_pts: float


def _load_csv(path: Path) -> List[Bar5m]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            rows.append(row)
    return normalize_ohlcv_bars(rows)


def _generate_synthetic_5m_pair(days: int = 10, seed: int = 42) -> tuple[List[Bar5m], List[Bar5m]]:
    """Generate deterministic multi-session 5m Nifty Spot & Futures bars with Supply/Demand impulses."""
    rng = random.Random(seed)
    spot_bars: List[Bar5m] = []
    fut_bars: List[Bar5m] = []
    price = 24400.0
    start_day = datetime(2026, 12, 1, 9, 15, tzinfo=IST)
    bars_per_day = 75  # 09:15 to 15:25 (5m)

    for d in range(days):
        day_dt = start_day + timedelta(days=d)
        while day_dt.weekday() >= 5:
            day_dt += timedelta(days=1)
        basis = 25.0 + rng.uniform(-3.0, 5.0)
        for m in range(bars_per_day):
            ts = day_dt + timedelta(minutes=5 * m)
            # Inject periodic institutional impulse moves into/away from zones
            if m in (12, 42):
                move = rng.choice([-32.0, 32.0])
                vol = int(rng.uniform(95_000, 140_000))
            else:
                drift = 2.0 if (d % 2 == 0 and m < 35) else (-2.0 if d % 2 == 1 and m < 35 else 0.0)
                move = drift + rng.gauss(0.0, 7.5)
                vol = int(rng.uniform(22_000, 42_000))

            o = round(price, 2)
            c = round(o + move, 2)
            wick = round(abs(rng.uniform(2.0, 6.0)), 2)
            h = round(max(o, c) + wick, 2)
            l = round(min(o, c) - wick, 2)
            spot_bars.append(Bar5m(ts, o, h, l, c, volume=0))
            fut_bars.append(
                Bar5m(
                    ts,
                    round(o + basis, 2),
                    round(h + basis, 2),
                    round(l + basis, 2),
                    round(c + basis, 2),
                    volume=vol,
                )
            )
            price = c
    return spot_bars, fut_bars


def run_replay_for_mode(
    spot_bars: List[Bar5m],
    fut_bars: List[Bar5m],
    ob_mode: str,
    buffer_pts: float = 15.0,
    target_pts: float = 45.0,
    stop_loss_pts: float = 20.0,
) -> ReplaySummary:
    aligned, _ = align_spot_and_futures_5m(spot_bars, fut_bars, futures_symbol="NIFTYFUT")
    cfg = VolumetricOBConfig(
        enabled=(ob_mode != "OFF"),
        mode=ob_mode,
        buffer_pts=buffer_pts,
        state_dir="/tmp/ob_replay_unused",
    )
    engine = VolumetricOrderBlockEngine(cfg, underlying="NIFTY", state_path=None)

    closes: List[float] = []
    spot_hist: List[Bar5m] = []
    fut_hist: List[Bar5m] = []
    spot_by_ts = {b.timestamp: b for b in spot_bars}
    fut_by_ts = {b.timestamp: b for b in fut_bars}

    in_trade = False
    trade_dir = SignalDirection.NEUTRAL
    entry_spot = 0.0
    trade_conf = 0.0
    filtered_count = 0
    pnls: List[float] = []

    for bar in aligned:
        spot_hist.append(spot_by_ts[bar.timestamp])
        fut_hist.append(fut_by_ts[bar.timestamp])
        closes.append(bar.close)

        if ob_mode != "OFF":
            engine.update(spot_hist, fut_hist, futures_symbol="NIFTYFUT", now_ist=bar.timestamp + timedelta(minutes=5))

        if len(closes) < 55:
            continue

        if in_trade:
            pts = (bar.close - entry_spot) if trade_dir == SignalDirection.BULLISH_CE else (entry_spot - bar.close)
            eod = bar.timestamp.time() >= time(15, 20)
            # CONFLUENCE books/trails tighter if profitable trade hits opposing OB
            ob_exit_hit = False
            if ob_mode == "CONFLUENCE" and pts >= 15.0:
                ctx = engine.get_context(bar.close, now_ist=bar.timestamp + timedelta(minutes=5))
                if trade_dir == SignalDirection.BULLISH_CE and ctx["near_supply_buffer"]:
                    ob_exit_hit = True
                elif trade_dir == SignalDirection.BEARISH_PE and ctx["near_demand_buffer"]:
                    ob_exit_hit = True

            if pts >= target_pts or pts <= -stop_loss_pts or ob_exit_hit or eod:
                if pts <= -stop_loss_pts:
                    realized = -stop_loss_pts
                elif pts >= target_pts:
                    realized = target_pts
                else:
                    realized = round(pts, 2)
                pnls.append(realized)
                in_trade = False
            continue

        if not (time(9, 25) <= bar.timestamp.time() <= time(14, 55)):
            continue

        ema10 = ema_series(closes, 10)
        dema20 = dema_series(closes, 20)
        ema50 = ema_series(closes, 50)
        bull_cross = ema10[-2] <= dema20[-2] and ema10[-1] > dema20[-1] and bar.close > ema50[-1]
        bear_cross = ema10[-2] >= dema20[-2] and ema10[-1] < dema20[-1] and bar.close < ema50[-1]

        if not bull_cross and not bear_cross:
            continue

        cand_dir = SignalDirection.BULLISH_CE if bull_cross else SignalDirection.BEARISH_PE
        base_conf = 0.65

        if ob_mode != "OFF":
            ctx = engine.get_context(bar.close, now_ist=bar.timestamp + timedelta(minutes=5))
            allowed, adj_conf, _, _ = engine.evaluate_entry_gate(cand_dir, ctx, base_conf)
            if not allowed:
                filtered_count += 1
                continue
            trade_conf = adj_conf
        else:
            trade_conf = base_conf

        in_trade = True
        trade_dir = cand_dir
        entry_spot = bar.close

    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p <= 0)
    total = len(pnls)
    total_pts = round(sum(pnls), 2)
    avg_pts = round(total_pts / total, 2) if total > 0 else 0.0
    win_rate = round((wins / total) * 100.0, 2) if total > 0 else 0.0

    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pnls:
        eq += p
        if eq > peak:
            peak = eq
        max_dd = max(max_dd, peak - eq)

    return ReplaySummary(
        ob_mode=ob_mode,
        total_trades=total,
        filtered_trades=filtered_count,
        wins=wins,
        losses=losses,
        win_rate_pct=win_rate,
        total_points=total_pts,
        avg_points_per_trade=avg_pts,
        max_drawdown_pts=round(max_dd, 2),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare OB_MODE=OFF, FILTER_ONLY, and CONFLUENCE on 5m Nifty Spot/Futures data")
    parser.add_argument("--spot-csv", default=None, help="Path to 5m Nifty Spot CSV")
    parser.add_argument("--futures-csv", default=None, help="Path to 5m Nifty Futures CSV")
    parser.add_argument("--days", type=int, default=12, help="Synthetic trading days when CSVs are not provided")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    if args.spot_csv and args.futures_csv:
        spot_bars = _load_csv(Path(args.spot_csv))
        fut_bars = _load_csv(Path(args.futures_csv))
    else:
        spot_bars, fut_bars = _generate_synthetic_5m_pair(days=args.days, seed=args.seed)

    results = [
        asdict(run_replay_for_mode(spot_bars, fut_bars, mode))
        for mode in ("OFF", "FILTER_ONLY", "CONFLUENCE")
    ]
    print(json.dumps({"replay_comparison": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
