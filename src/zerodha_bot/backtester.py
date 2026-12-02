"""Backtest and historical replay engine for Option-Bot."""

from __future__ import annotations

import csv
import math
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .config import BotConfig, UnderlyingSpec
from .execution import estimate_zerodha_option_charges
from .kite_adapter import bs_option_price, next_weekly_expiry, round_to_strike
from .models import (
    Bar1m,
    FuturesContract,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    Position,
)
from .option_chain import OptionChainAnalyzer
from .risk import RiskManager
from .storage import BotStorage
from .strategy import OptionBuyingStrategy


@dataclass(frozen=True)
class BacktestTrade:
    underlying: str
    tradingsymbol: str
    option_type: str
    quantity: int
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    exit_reason: str
    gross_pnl: float
    charges: float
    net_pnl: float
    signal_reason: str


@dataclass
class BacktestReport:
    source: str
    underlying: str
    days: int
    total_trades: int
    wins: int
    losses: int
    win_rate_pct: float
    gross_pnl: float
    total_charges: float
    net_pnl: float
    profit_factor: float
    max_drawdown_inr: float
    avg_win_inr: float
    avg_loss_inr: float
    expectancy_inr: float
    trades: List[BacktestTrade] = field(default_factory=list)


def load_bars_csv(csv_path: Path) -> List[Bar1m]:
    """Load 1-minute OHLCV bars from a CSV with columns: timestamp,open,high,low,close,volume[,oi]."""
    bars: List[Bar1m] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            ts_raw = row.get("timestamp") or row.get("date") or ""
            ts = datetime.fromisoformat(ts_raw.strip()[:19])
            bars.append(
                Bar1m(
                    timestamp=ts,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=int(float(row.get("volume") or 0)),
                    oi=int(float(row.get("oi") or 0)),
                )
            )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def compute_backtest_metrics(
    source: str,
    underlying: str,
    days: int,
    trades: Sequence[BacktestTrade],
) -> BacktestReport:
    total = len(trades)
    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl <= 0]

    gross_pnl = round(sum(t.gross_pnl for t in trades), 2)
    total_charges = round(sum(t.charges for t in trades), 2)
    net_pnl = round(sum(t.net_pnl for t in trades), 2)

    sum_wins = sum(t.net_pnl for t in wins)
    sum_losses_abs = abs(sum(t.net_pnl for t in losses))
    if sum_losses_abs > 0:
        profit_factor = round(sum_wins / sum_losses_abs, 2)
    else:
        profit_factor = round(sum_wins, 2) if sum_wins > 0 else 0.0

    # Compute peak-to-trough max drawdown on cumulative net PnL curve
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        equity += t.net_pnl
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

    win_rate = round((len(wins) / total) * 100.0, 2) if total > 0 else 0.0
    avg_win = round(sum_wins / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(t.net_pnl for t in losses) / len(losses), 2) if losses else 0.0
    expectancy = round(net_pnl / total, 2) if total > 0 else 0.0

    return BacktestReport(
        source=source,
        underlying=underlying,
        days=days,
        total_trades=total,
        wins=len(wins),
        losses=len(losses),
        win_rate_pct=win_rate,
        gross_pnl=gross_pnl,
        total_charges=total_charges,
        net_pnl=net_pnl,
        profit_factor=profit_factor,
        max_drawdown_inr=round(max_dd, 2),
        avg_win_inr=avg_win,
        avg_loss_inr=avg_loss,
        expectancy_inr=expectancy,
        trades=list(trades),
    )


def export_trades_csv(report: BacktestReport, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "underlying",
                "tradingsymbol",
                "option_type",
                "quantity",
                "entry_time",
                "exit_time",
                "entry_price",
                "exit_price",
                "exit_reason",
                "gross_pnl",
                "charges",
                "net_pnl",
                "signal_reason",
            ]
        )
        for t in report.trades:
            writer.writerow(
                [
                    t.underlying,
                    t.tradingsymbol,
                    t.option_type,
                    t.quantity,
                    t.entry_time.isoformat(),
                    t.exit_time.isoformat(),
                    t.entry_price,
                    t.exit_price,
                    t.exit_reason,
                    t.gross_pnl,
                    t.charges,
                    t.net_pnl,
                    t.signal_reason,
                ]
            )


def _synthetic_chain_for_bar(
    spec: UnderlyingSpec,
    fut_bar: Bar1m,
    prev_fut_close: float,
    ce_bar: Bar1m,
    pe_bar: Bar1m,
    atm: float,
    expiry: date,
    ce_token: int,
    pe_token: int,
) -> OptionChainSnapshot:
    spot = round(fut_bar.close * 0.9995, 2)
    mom = fut_bar.close - prev_fut_close
    ce_oi = 450_000 if mom >= 0 else 850_000
    pe_oi = 850_000 if mom >= 0 else 450_000
    ce_chg = 30_000 if mom >= 0 else 190_000
    pe_chg = 190_000 if mom >= 0 else 30_000
    exp_tag = expiry.strftime("%y%b%d").upper()

    ce_quote = OptionQuote(
        tradingsymbol=f"{spec.fo_name}{exp_tag}{int(atm)}CE",
        instrument_token=ce_token,
        exchange=spec.fo_exchange,
        underlying=spec.symbol,
        expiry=expiry,
        strike=atm,
        option_type=OptionType.CE,
        lot_size=spec.lot_size,
        ltp=ce_bar.close,
        bid=round(max(0.05, ce_bar.close * 0.996), 2),
        ask=round(ce_bar.close * 1.004, 2),
        oi=ce_oi,
        oi_change=ce_chg,
        volume=max(25_000, ce_bar.volume),
        timestamp=fut_bar.timestamp,
    )
    pe_quote = OptionQuote(
        tradingsymbol=f"{spec.fo_name}{exp_tag}{int(atm)}PE",
        instrument_token=pe_token,
        exchange=spec.fo_exchange,
        underlying=spec.symbol,
        expiry=expiry,
        strike=atm,
        option_type=OptionType.PE,
        lot_size=spec.lot_size,
        ltp=pe_bar.close,
        bid=round(max(0.05, pe_bar.close * 0.996), 2),
        ask=round(pe_bar.close * 1.004, 2),
        oi=pe_oi,
        oi_change=pe_chg,
        volume=max(25_000, pe_bar.volume),
        timestamp=fut_bar.timestamp,
    )
    fut_contract = FuturesContract(
        tradingsymbol=f"{spec.fo_name}FUT",
        instrument_token=900_001,
        exchange=spec.fo_exchange,
        underlying=spec.symbol,
        expiry=expiry,
        lot_size=spec.lot_size,
        ltp=fut_bar.close,
        day_volume=fut_bar.volume,
        oi=4_000_000,
    )
    return OptionChainSnapshot(
        underlying=spec.symbol,
        spot_price=spot,
        futures_price=fut_bar.close,
        expiry=expiry,
        atm_strike=atm,
        timestamp=fut_bar.timestamp,
        futures=fut_contract,
        calls={atm: ce_quote},
        puts={atm: pe_quote},
    )


def _process_backtest_exit(
    config: BotConfig,
    strategy: OptionBuyingStrategy,
    risk: RiskManager,
    open_pos: Position,
    cur_opt_ltp: float,
    opt_window: Sequence[Bar1m],
    bar_ts: datetime,
    slippage_bps: float,
    cash: float,
    trades: List[BacktestTrade],
) -> tuple[Optional[Position], float]:
    """Shared exit handler for simulated and CSV backtests."""
    cur_time = bar_ts.time()
    exit_reason: Optional[str] = None
    if cur_time >= config.square_off_time:
        exit_reason = "EOD_SQUARE_OFF"
    elif risk.is_kill_switch_triggered([open_pos]):
        exit_reason = "DAILY_KILL_SWITCH"
    else:
        exit_reason = strategy.check_exit(open_pos, cur_opt_ltp, opt_window)

    if exit_reason:
        exit_px = round(max(0.05, cur_opt_ltp * (1.0 - slippage_bps / 10_000.0)), 2)
        charges = estimate_zerodha_option_charges(open_pos.entry_price, exit_px, open_pos.quantity)
        gross = round((exit_px - open_pos.entry_price) * open_pos.quantity, 2)
        net = round(gross - charges, 2)
        cash += exit_px * open_pos.quantity - charges
        risk.record_exit(net, exit_reason, bar_ts)
        trades.append(
            BacktestTrade(
                underlying=open_pos.underlying,
                tradingsymbol=open_pos.tradingsymbol,
                option_type=open_pos.option_type.value,
                quantity=open_pos.quantity,
                entry_time=open_pos.opened_at,
                exit_time=bar_ts,
                entry_price=open_pos.entry_price,
                exit_price=exit_px,
                exit_reason=exit_reason,
                gross_pnl=gross,
                charges=charges,
                net_pnl=net,
                signal_reason=open_pos.reason,
            )
        )
        return None, cash

    return open_pos, cash


def run_simulated_backtest(
    config: BotConfig,
    underlying: str = "NIFTY",
    days: int = 15,
    seed: int = 42,
    slippage_bps: float = 15.0,
) -> BacktestReport:
    """
    Generate realistic multi-regime 1m Futures + Weekly Option bars over `days` sessions
    and replay bar-by-bar through OptionBuyingStrategy and RiskManager.
    """
    spec = config.underlying_specs[underlying.upper()]
    rng = random.Random(seed)
    base_spot = 24350.0 if spec.symbol == "NIFTY" else (80100.0 if spec.symbol == "SENSEX" else 52000.0)
    regimes = [0.00018, -0.00018, 0.00002, 0.00022, -0.00015]  # bull, bear, chop, breakout, pullback

    # Build 1 warmup day + `days` test days (375 1-min bars/day: 09:15 to 15:29)
    total_days = days + 1
    start_day = date.today() - timedelta(days=total_days)
    fut_bars: List[Bar1m] = []
    price = base_spot
    cur_date = start_day
    day_idx = 0

    while day_idx < total_days:
        if cur_date.weekday() >= 5:
            cur_date += timedelta(days=1)
            continue
        drift_base = regimes[day_idx % len(regimes)]
        day_start = datetime.combine(cur_date, time(9, 15))
        for m in range(375):
            ts = day_start + timedelta(minutes=m)
            # Mid-day reversal flavor on some sessions
            drift = drift_base if m < 180 or day_idx % 2 == 0 else -drift_base * 0.8
            ret = drift + rng.gauss(0.0, 0.00045)
            o = round(price, 2)
            c = round(o * (1.0 + ret), 2)
            wick = abs(o * rng.uniform(0.0001, 0.0005))
            vol = int(rng.uniform(12_000, 32_000))
            if abs(ret) > 0.00065:
                vol = int(vol * 2.1)
            fut_bars.append(
                Bar1m(ts, o, round(max(o, c) + wick, 2), round(min(o, c) - wick, 2), c, volume=vol)
            )
            price = c
        day_idx += 1
        cur_date += timedelta(days=1)

    # Price ATM CE and PE series relative to each day's open strike
    strategy = OptionBuyingStrategy(config.strategy)
    risk = RiskManager(config.risk)
    trades: List[BacktestTrade] = []
    open_pos: Optional[Position] = None
    cash = 10_000_000.0

    ce_tok = 100_001
    pe_tok = 100_002
    ce_bars: List[Bar1m] = []
    pe_bars: List[Bar1m] = []
    cur_day_strike = round_to_strike(fut_bars[0].open, spec.strike_step)
    cur_session_date: Optional[date] = None

    for idx, fb in enumerate(fut_bars):
        if fb.timestamp.date() != cur_session_date:
            cur_session_date = fb.timestamp.date()
            cur_day_strike = round_to_strike(fb.open, spec.strike_step)
            risk.reset_if_new_day(fb.timestamp)

        expiry = next_weekly_expiry(fb.timestamp.date(), spec.weekly_expiry_weekday)
        days_left = max((expiry - fb.timestamp.date()).days, 1)
        tte = days_left / 365.0
        ce_c, _ = bs_option_price(fb.close, cur_day_strike, tte, 0.15, OptionType.CE)
        pe_c, _ = bs_option_price(fb.close, cur_day_strike, tte, 0.155, OptionType.PE)
        ce_o, _ = bs_option_price(fb.open, cur_day_strike, tte, 0.15, OptionType.CE)
        pe_o, _ = bs_option_price(fb.open, cur_day_strike, tte, 0.155, OptionType.PE)
        opt_vol = max(2_000, int(fb.volume * 0.45))

        ce_bars.append(Bar1m(fb.timestamp, ce_o, max(ce_o, ce_c), min(ce_o, ce_c), ce_c, volume=opt_vol))
        pe_bars.append(Bar1m(fb.timestamp, pe_o, max(pe_o, pe_c), min(pe_o, pe_c), pe_c, volume=opt_vol))

        # Skip warmup day (first 375 bars)
        if idx < 375:
            continue

        cur_time = fb.timestamp.time()
        fut_window = fut_bars[max(0, idx - 239) : idx + 1]
        ce_window = ce_bars[max(0, idx - 239) : idx + 1]
        pe_window = pe_bars[max(0, idx - 239) : idx + 1]

        if open_pos is not None:
            cur_opt_ltp = ce_c if open_pos.option_type == OptionType.CE else pe_c
            pos_opt_win = ce_window if open_pos.option_type == OptionType.CE else pe_window
            open_pos, cash = _process_backtest_exit(
                config,
                strategy,
                risk,
                open_pos,
                cur_opt_ltp,
                pos_opt_win,
                fb.timestamp,
                slippage_bps,
                cash,
                trades,
            )
            continue

        if cur_time < config.market_open_time or cur_time > config.no_new_entry_after:
            continue

        snap = _synthetic_chain_for_bar(
            spec,
            fb,
            fut_bars[idx - 1].close,
            ce_bars[-1],
            pe_bars[-1],
            cur_day_strike,
            expiry,
            ce_tok,
            pe_tok,
        )
        sig = strategy.evaluate(spec, fut_window, snap, {ce_tok: ce_window, pe_tok: pe_window})
        if sig is None:
            continue

        dec = risk.evaluate_entry(sig, spec, [], available_margin=cash, now=fb.timestamp)
        if not dec.allowed:
            continue

        fill_px = round(sig.entry_price * (1.0 + slippage_bps / 10_000.0), 2)
        cash -= fill_px * dec.quantity
        risk.record_entry(fb.timestamp)
        open_pos = Position(
            position_id=f"BT-{len(trades) + 1}",
            underlying=spec.symbol,
            tradingsymbol=sig.contract.tradingsymbol,
            exchange=spec.fo_exchange,
            expiry=expiry,
            strike=cur_day_strike,
            option_type=sig.option_type,
            quantity=dec.quantity,
            lot_size=spec.lot_size,
            entry_price=fill_px,
            current_price=fill_px,
            stop_loss=round(max(0.5, fill_px * (1.0 - config.strategy.stop_loss_pct / 100.0)), 2),
            target=round(fill_px * (1.0 + config.strategy.trailing_trigger_pct / 100.0), 2),
            highest_price=fill_px,
            trailing_active=False,
            opened_at=fb.timestamp,
            entry_order_id=f"BT-ORD-{len(trades) + 1}",
            reason=sig.reason,
        )

    return compute_backtest_metrics("simulated", spec.symbol, days, trades)


def run_csv_pair_backtest(
    config: BotConfig,
    underlying: str,
    futures_csv: Path,
    option_csv: Path,
    option_type: OptionType = OptionType.CE,
    slippage_bps: float = 15.0,
) -> BacktestReport:
    """Replay aligned 1m Futures + 1m Option CSVs through OptionBuyingStrategy and RiskManager."""
    spec = config.underlying_specs[underlying.upper()]
    fut_bars = load_bars_csv(futures_csv)
    opt_bars = load_bars_csv(option_csv)
    opt_by_ts: Dict[datetime, Bar1m] = {b.timestamp: b for b in opt_bars}
    aligned: List[tuple[Bar1m, Bar1m]] = [
        (fb, opt_by_ts[fb.timestamp]) for fb in fut_bars if fb.timestamp in opt_by_ts
    ]
    if len(aligned) < 205:
        return compute_backtest_metrics("csv", spec.symbol, 0, [])

    strategy = OptionBuyingStrategy(config.strategy)
    risk = RiskManager(config.risk)
    trades: List[BacktestTrade] = []
    open_pos: Optional[Position] = None
    cash = 10_000_000.0
    fut_hist: List[Bar1m] = []
    opt_hist: List[Bar1m] = []
    opt_tok = 200_001 if option_type == OptionType.CE else 200_002
    days_seen = set()

    for idx, (fb, ob) in enumerate(aligned):
        fut_hist.append(fb)
        opt_hist.append(ob)
        days_seen.add(fb.timestamp.date())
        risk.reset_if_new_day(fb.timestamp)
        if len(opt_hist) < 201:
            continue

        cur_time = fb.timestamp.time()
        fut_win = fut_hist[-240:]
        opt_win = opt_hist[-240:]

        if open_pos is not None:
            open_pos, cash = _process_backtest_exit(
                config,
                strategy,
                risk,
                open_pos,
                ob.close,
                opt_win,
                fb.timestamp,
                slippage_bps,
                cash,
                trades,
            )
            continue

        if cur_time < config.market_open_time or cur_time > config.no_new_entry_after:
            continue

        atm = round_to_strike(fb.close, spec.strike_step)
        expiry = next_weekly_expiry(fb.timestamp.date(), spec.weekly_expiry_weekday)
        ce_bar = ob if option_type == OptionType.CE else Bar1m(ob.timestamp, 100.0, 100.0, 100.0, 100.0, 1000)
        pe_bar = ob if option_type == OptionType.PE else Bar1m(ob.timestamp, 100.0, 100.0, 100.0, 100.0, 1000)
        snap = _synthetic_chain_for_bar(
            spec, fb, fut_hist[-2].close, ce_bar, pe_bar, atm, expiry, 200_001, 200_002
        )
        sig = strategy.evaluate(spec, fut_win, snap, {opt_tok: opt_win})
        if sig is None or sig.option_type != option_type:
            continue

        dec = risk.evaluate_entry(sig, spec, [], available_margin=cash, now=fb.timestamp)
        if not dec.allowed:
            continue

        fill_px = round(sig.entry_price * (1.0 + slippage_bps / 10_000.0), 2)
        cash -= fill_px * dec.quantity
        risk.record_entry(fb.timestamp)
        open_pos = Position(
            position_id=f"CSV-{len(trades) + 1}",
            underlying=spec.symbol,
            tradingsymbol=sig.contract.tradingsymbol,
            exchange=spec.fo_exchange,
            expiry=expiry,
            strike=atm,
            option_type=sig.option_type,
            quantity=dec.quantity,
            lot_size=spec.lot_size,
            entry_price=fill_px,
            current_price=fill_px,
            stop_loss=round(max(0.5, fill_px * (1.0 - config.strategy.stop_loss_pct / 100.0)), 2),
            target=round(fill_px * (1.0 + config.strategy.trailing_trigger_pct / 100.0), 2),
            highest_price=fill_px,
            trailing_active=False,
            opened_at=fb.timestamp,
            entry_order_id=f"CSV-ORD-{len(trades) + 1}",
            reason=sig.reason,
        )

    return compute_backtest_metrics("csv", spec.symbol, len(days_seen), trades)


def run_sqlite_candles_summary(db_path: str) -> Dict[str, int]:
    """Inspect how many recorded 1m candles exist per instrument in SQLite."""
    store = BotStorage(db_path)
    try:
        cur = store._conn.execute(
            "SELECT tradingsymbol, instrument_role, COUNT(*) AS cnt FROM candles_1m GROUP BY tradingsymbol, instrument_role"
        )
        return {f"{r['tradingsymbol']} ({r['instrument_role']})": int(r["cnt"]) for r in cur.fetchall()}
    finally:
        store.close()
