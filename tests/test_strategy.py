"""Tests for DEMA(20), EMA(50), multi-strike selection, split volume, and partial 50% exits."""

from datetime import date, datetime, timedelta

from zerodha_bot.config import DEFAULT_UNDERLYINGS, StrategyConfig
from zerodha_bot.indicators import (
    dema_series,
    detect_any_golden_cross,
    ema_series,
    session_vwap,
    volume_sma,
)
from zerodha_bot.models import (
    Bar1m,
    FuturesContract,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    Position,
    SignalDirection,
)
from zerodha_bot.strategy import OptionBuyingStrategy


def _make_bars_from_closes(
    closes: list[float],
    volumes: list[int] | None = None,
    start_dt: datetime = datetime(2026, 12, 1, 9, 15),
) -> list[Bar1m]:
    vols = volumes or [10_000] * len(closes)
    return [
        Bar1m(
            timestamp=start_dt + timedelta(minutes=i),
            open=c - 0.5,
            high=c + 1.0,
            low=c - 1.0,
            close=c,
            volume=vols[i],
        )
        for i, c in enumerate(closes)
    ]


def _bull_snapshot(spot: float = 24360.0, fut: float = 24375.0, atm: float = 24350.0) -> OptionChainSnapshot:
    calls = {
        atm: OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(atm)}CE",
            instrument_token=101,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 3),
            strike=atm,
            option_type=OptionType.CE,
            lot_size=75,
            ltp=140.0,
            bid=139.5,
            ask=140.5,
            oi=300_000,
            oi_change=20_000,
            volume=80_000,
        ),
        atm + 50: OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(atm + 50)}CE",
            instrument_token=102,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 3),
            strike=atm + 50,
            option_type=OptionType.CE,
            lot_size=75,
            ltp=105.0,
            bid=104.5,
            ask=105.5,
            oi=450_000,
            oi_change=25_000,
            volume=65_000,
        ),
        atm + 100: OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(atm + 100)}CE",
            instrument_token=103,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 3),
            strike=atm + 100,
            option_type=OptionType.CE,
            lot_size=75,
            ltp=75.0,
            bid=74.5,
            ask=75.5,
            oi=900_000,
            oi_change=30_000,
            volume=50_000,
        ),
    }
    puts = {
        atm: OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(atm)}PE",
            instrument_token=201,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 3),
            strike=atm,
            option_type=OptionType.PE,
            lot_size=75,
            ltp=120.0,
            bid=119.5,
            ask=120.5,
            oi=900_000,
            oi_change=250_000,
            volume=80_000,
        ),
    }
    return OptionChainSnapshot(
        underlying="NIFTY",
        spot_price=spot,
        futures_price=fut,
        expiry=date(2026, 12, 3),
        atm_strike=atm,
        timestamp=datetime(2026, 12, 1, 11, 30),
        futures=FuturesContract("NIFTY26DECFUT", 999, "NFO", "NIFTY", date(2026, 12, 31), 75, fut, 500000, 4000000),
        calls=calls,
        puts=puts,
    )


def test_session_vwap_dema_and_volume_sma() -> None:
    yesterday = [
        Bar1m(datetime(2026, 11, 30, 15, 0), 500.0, 500.0, 500.0, 500.0, volume=1_000_000)
    ]
    today = [
        Bar1m(datetime(2026, 12, 1, 9, 15), 100.0, 100.0, 100.0, 100.0, volume=100),
        Bar1m(datetime(2026, 12, 1, 9, 16), 110.0, 110.0, 110.0, 110.0, volume=100),
    ]
    assert session_vwap(yesterday + today) == 105.0

    vol_bars = _make_bars_from_closes([100.0] * 21, volumes=[100] * 20 + [300])
    assert volume_sma(vol_bars, 20) == 100.0

    # DEMA = 2*EMA - EMA(EMA) reacts faster than EMA on ramp
    ramp = [100.0] * 20 + [100.0 + i * 2.0 for i in range(1, 15)]
    e20 = ema_series(ramp, 20)
    d20 = dema_series(ramp, 20)
    assert d20[-1] > e20[-1]


def test_detect_any_golden_cross_with_dema20() -> None:
    assert detect_any_golden_cross([9.0, 11.0], [10.0, 10.5], [20.0, 20.0], [30.0, 30.0], 1) == "EMA10xDEMA20"
    assert detect_any_golden_cross([15.0, 15.0], [19.0, 21.0], [20.0, 20.5], [30.0, 30.0], 1) == "DEMA20xEMA50"
    assert detect_any_golden_cross([10.0, 10.0, 10.0], [12.0, 12.0, 12.0], [19.0, 21.0, 22.0], [20.0, 20.5, 20.6], 2) == "EMA50xEMA200"


def test_stage2_dema20_ema50_split_volume_and_multi_strike_fallback() -> None:
    cfg = StrategyConfig(
        rsi_bull_max=100.0,
        pcr_bull_min=1.0,
        option_volume_surge_multiplier=1.5,
        futures_volume_surge_multiplier=1.0,
        crossover_lookback_bars=2,
    )
    strat = OptionBuyingStrategy(cfg)
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    # Futures volume is 1.1x (>= 1.0x pass, would have failed old 1.5x rule!)
    fut_closes = [24200.0 + i * 2.5 for i in range(40)]
    fut_vols = [10_000] * 39 + [11_000]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=fut_vols)
    snap = _bull_snapshot(spot=24290.0, fut=fut_closes[-1], atm=24350.0)

    # Strong option breakout passing > VWAP, > EMA9, > DEMA20, > EMA50, and EMA10xDEMA20
    opt_closes = [100.0] * 195 + [98.0, 97.0, 96.0, 96.0, 99.0, 106.0, 115.0, 125.0]
    opt_vols = [5_000] * (len(opt_closes) - 1) + [10_000]  # 2.0x >= 1.5x
    good_opt_bars = _make_bars_from_closes(opt_closes, volumes=opt_vols)

    # Flat bars for ATM (101) -> fails; ATM+50 (102) has valid crossover -> gets selected!
    flat_opt_bars = _make_bars_from_closes([100.0] * len(opt_closes), volumes=opt_vols)
    sig = strat.evaluate(spec, fut_bars, snap, {101: flat_opt_bars, 102: good_opt_bars})
    assert sig is not None
    assert sig.contract.strike == 24400.0  # ATM+50 selected!
    assert sig.direction == SignalDirection.BULLISH_CE
    assert sig.metadata["opt_close"] > sig.metadata["opt_dema20"]
    assert sig.metadata["opt_close"] > sig.metadata["opt_ema50"]

    # Blocked if Futures volume < 1.0x
    low_fut = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [8_000])
    assert strat.evaluate(spec, low_fut, snap, {102: good_opt_bars}) is None

    # Blocked if Option volume < 1.5x
    low_opt = _make_bars_from_closes(opt_closes, volumes=[5_000] * (len(opt_closes) - 1) + [6_000])
    assert strat.evaluate(spec, fut_bars, snap, {102: low_opt}) is None

    # Blocked if Option Close <= EMA(50) (elevated historical EMA50 above current breakout)
    high_ema50_closes = [180.0] * 170 + [100.0] * 25 + [98.0, 97.0, 99.0, 106.0, 112.0]
    high_ema50_bars = _make_bars_from_closes(high_ema50_closes, volumes=[5_000] * (len(high_ema50_closes) - 1) + [12_000])
    assert strat.evaluate(spec, fut_bars, snap, {102: high_ema50_bars}) is None


def test_trailing_sl_10_pct_post_15_pct_and_ema10_close_exit() -> None:
    cfg = StrategyConfig(stop_loss_pct=20.0, trailing_trigger_pct=15.0, trailing_sl_offset_pct=10.0)
    strat = OptionBuyingStrategy(cfg)

    pos = Position(
        position_id="POS-3",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24350CE",
        exchange="NFO",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        quantity=225,
        lot_size=75,
        initial_quantity=225,
        entry_price=100.0,
        current_price=100.0,
        stop_loss=80.0,
        target=115.0,
        highest_price=100.0,
        trailing_active=False,
        opened_at=datetime.now(),
        entry_order_id="ORD-3",
    )
    # Before +15% (+12%) -> SL stays 80.0, no exit
    assert strat.check_exit(pos, 112.0, []) is None
    assert pos.trailing_active is False
    assert pos.stop_loss == 80.0

    # At +15% (115.0) -> 10% trailing activates: SL = 115 * 0.90 = 103.50 (no partial exit!)
    assert strat.check_exit(pos, 115.0, []) is None
    assert pos.trailing_active is True
    assert pos.stop_loss == 103.5
    assert pos.quantity == 225

    # Price rallies to 140.0 -> SL trails to 140 * 0.90 = 126.0
    assert strat.check_exit(pos, 140.0, []) is None
    assert pos.stop_loss == 126.0

    # Pullback to 125.5 -> TRAILING_SL exits full position
    assert strat.check_exit(pos, 125.5, []) == "TRAILING_SL"

    # Separate check: closed 1m option candle below EMA(10) exits immediately
    pos_ema = Position(
        position_id="POS-EMA",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24350CE",
        exchange="NFO",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        quantity=225,
        lot_size=75,
        initial_quantity=225,
        entry_price=100.0,
        current_price=105.0,
        stop_loss=80.0,
        target=115.0,
        highest_price=105.0,
        trailing_active=False,
        opened_at=datetime.now(),
        entry_order_id="ORD-EMA",
    )
    bars_below_ema10 = _make_bars_from_closes([110.0] * 12 + [104.0])
    assert strat.check_exit(pos_ema, 104.0, bars_below_ema10) == "OPT_1M_BELOW_EMA10"


def test_tuned_defaults_and_strategy_diagnostic_messages() -> None:
    cfg = StrategyConfig()
    assert cfg.min_confidence == 0.55
    assert cfg.option_volume_surge_multiplier == 1.2
    assert cfg.crossover_lookback_bars == 6

    strat = OptionBuyingStrategy(StrategyConfig(rsi_bull_max=100.0, pcr_bull_min=1.0))
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    # Too few futures bars
    assert strat.evaluate(spec, _make_bars_from_closes([24000.0] * 5), _bull_snapshot(), {}) is None
    assert "FutBars=" in strat.last_diagnostic

    # Mixed Stage 1 (score below 0.55)
    flat_fut = _make_bars_from_closes([24350.0] * 30)
    mixed_snap = _bull_snapshot(spot=24360.0, fut=24340.0, atm=24350.0)
    assert strat.evaluate(spec, flat_fut, mixed_snap, {}) is None
    assert strat.last_diagnostic.startswith("Stage1:")
    assert "< 0.55" in strat.last_diagnostic

    # Strong Stage 1 + Stage 2 OptVol below 1.2x -> logs exact OptVol failure
    fut_closes = [24200.0 + i * 2.5 for i in range(40)]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [11_000])
    bull_snap = _bull_snapshot(spot=24290.0, fut=fut_closes[-1], atm=24350.0)
    opt_closes = [100.0] * 195 + [98.0, 97.0, 96.0, 96.0, 99.0, 106.0, 115.0, 125.0]
    low_vol_bars = _make_bars_from_closes(opt_closes, volumes=[5_000] * (len(opt_closes) - 1) + [5_200])
    assert strat.evaluate(spec, fut_bars, bull_snap, {101: low_vol_bars}) is None
    assert "Stage2:" in strat.last_diagnostic
    assert "OptVol(" in strat.last_diagnostic
