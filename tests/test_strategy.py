"""Tests for DEMA(20), EMA(50), multi-strike selection, split volume, and partial 50% exits."""

from datetime import date, datetime, timedelta
from pathlib import Path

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
        atm - 50: OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(atm - 50)}CE",
            instrument_token=102,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 3),
            strike=atm - 50,
            option_type=OptionType.CE,
            lot_size=75,
            ltp=175.0,
            bid=174.5,
            ask=175.5,
            oi=450_000,
            oi_change=25_000,
            volume=65_000,
        ),
        atm + 50: OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(atm + 50)}CE",
            instrument_token=103,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 3),
            strike=atm + 50,
            option_type=OptionType.CE,
            lot_size=75,
            ltp=105.0,
            bid=104.5,
            ask=105.5,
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
    )
    strat = OptionBuyingStrategy(cfg)
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    # Futures volume is 1.1x (>= 1.0x pass)
    fut_closes = [24200.0 + i * 2.5 for i in range(40)]
    fut_vols = [10_000] * 39 + [11_000]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=fut_vols)
    snap = _bull_snapshot(spot=24290.0, fut=fut_closes[-1], atm=24350.0)

    # 15-minute downtrend/base below all MAs (EMA50/EMA200 on top), then single breakout bar above top_ma!
    base_15 = [99.0 - i * 0.4 for i in range(15)]  # 99.0 down to 93.4 -> strictly below MAs (~100+)
    opt_closes = [102.0] * 185 + base_15 + [106.0]
    opt_vols = [5_000] * (len(opt_closes) - 1) + [10_000]  # 2.0x >= 1.5x
    good_opt_bars = _make_bars_from_closes(opt_closes, volumes=opt_vols)

    # Flat bars for ATM (101) -> fails; 1-step ITM ATM-50 (102) crosses top-most MA -> gets selected!
    flat_opt_bars = _make_bars_from_closes([100.0] * len(opt_closes), volumes=opt_vols)
    sig = strat.evaluate(spec, fut_bars, snap, {101: flat_opt_bars, 102: good_opt_bars})
    assert sig is not None
    assert sig.contract.strike == 24300.0  # 1-step ITM (ATM-50) selected when ATM fails!
    assert sig.direction == SignalDirection.BULLISH_CE
    assert sig.metadata["opt_close"] > sig.metadata["top_ma_value"]

    # When BOTH ATM (101) and ITM (102) pass, ATM has strict priority!
    sig_atm = strat.evaluate(spec, fut_bars, snap, {101: good_opt_bars, 102: good_opt_bars})
    assert sig_atm is not None
    assert sig_atm.contract.strike == 24350.0

    # Blocked if Futures volume < 1.0x
    low_fut = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [8_000])
    assert strat.evaluate(spec, low_fut, snap, {102: good_opt_bars}) is None

    # Blocked if Option volume < 1.5x
    low_opt = _make_bars_from_closes(opt_closes, volumes=[5_000] * (len(opt_closes) - 1) + [6_000])
    assert strat.evaluate(spec, fut_bars, snap, {102: low_opt}) is None

    # Blocked if price was falling from ABOVE top-most MA in the last 15 mins (bounce-from-top guard)
    bounce_closes = [100.0] * 185 + [112.0, 111.0, 110.0] + [99.0 - i * 0.4 for i in range(12)] + [115.0]
    bounce_bars = _make_bars_from_closes(bounce_closes, volumes=[5_000] * (len(bounce_closes) - 1) + [12_000])
    assert strat.evaluate(spec, fut_bars, snap, {102: bounce_bars}) is None
    assert "15mAboveTopMA" in strat.last_diagnostic

    # Blocked if price crosses EMA10/DEMA20/EMA50 but is still BELOW top-most EMA(200)
    # Put high-price warmup bars on yesterday so today's 09:15 session VWAP stays low (~99) while EMA(200) stays ~140+
    yest_start = datetime(2026, 11, 30, 12, 0)
    yest_bars = _make_bars_from_closes([180.0] * 170, volumes=[5_000] * 170, start_dt=yest_start)
    today_closes = [102.0] * 15 + base_15 + [115.0]
    today_bars = _make_bars_from_closes(
        today_closes,
        volumes=[5_000] * (len(today_closes) - 1) + [12_000],
        start_dt=datetime(2026, 12, 1, 9, 15),
    )
    high_ema200_bars = yest_bars + today_bars
    assert strat.evaluate(spec, fut_bars, snap, {102: high_ema200_bars}) is None
    assert "<=TopMA(EMA200" in strat.last_diagnostic


def test_15m_pullback_reversal_option_a_rules() -> None:
    from zerodha_bot.indicators import check_15m_below_mas

    cfg = StrategyConfig(
        rsi_bull_max=100.0,
        pcr_bull_min=1.0,
        option_volume_surge_multiplier=1.5,
        futures_volume_surge_multiplier=1.0,
    )
    strat = OptionBuyingStrategy(cfg)
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    fut_closes = [24200.0 + i * 2.5 for i in range(40)]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [12_000])
    snap = _bull_snapshot(spot=24290.0, fut=fut_closes[-1], atm=24350.0)

    # Uptrend establishes EMA10 > DEMA20 > EMA50 > EMA200:
    # 170 bars at 95 -> 25 bars climbing 100..124 -> peak at 124 (> top_ma),
    # then 4-bar shallow pullback closing below EMA10/DEMA20 (117, 115, 114) while holding low > EMA50 (~107),
    # then breakout bar 125 crossing above top-most MA!
    uptrend = [95.0] * 175 + [100.0 + i for i in range(25)]  # ends at 124.0 (200 bars)
    pullback_bars = [117.0, 115.0, 114.5, 115.5]  # closed below top_ma (~120), stayed well above 3rd MA EMA50 (~107)
    breakout = [126.0]
    closes = uptrend + pullback_bars + breakout
    vols = [5_000] * (len(closes) - 1) + [11_000]
    bars = [
        Bar1m(
            timestamp=datetime(2026, 12, 1, 9, 15) + timedelta(minutes=i),
            open=c + 0.3 if c in pullback_bars else c - 0.5,
            high=c + 0.5,
            low=c - 0.3,
            close=c,
            volume=vols[i],
        )
        for i, c in enumerate(closes)
    ]

    sig = strat.evaluate(spec, fut_bars, snap, {101: bars})
    assert sig is not None
    assert "15mPullbackRevOK" in sig.reason

    # Also test prepare_armed_triggers arms when breakout bar hasn't happened yet
    armed = strat.prepare_armed_triggers(spec, fut_bars, snap, {101: bars[:-1]})
    assert len(armed) == 1
    assert armed[0].contract.strike == 24350.0

    # Rejected if pullback wick touches the 3rd MA down (sorted_desc[2], e.g. EMA50 ~107)
    touched_bars = list(bars)
    bad_bar = touched_bars[-2]
    touched_bars[-2] = Bar1m(bad_bar.timestamp, bad_bar.open, bad_bar.high, 102.0, bad_bar.close, bad_bar.volume)
    assert strat.evaluate(spec, fut_bars, snap, {101: touched_bars}) is None
    assert "15mAboveTopMA" in strat.last_diagnostic

    # Rejected if price merely stayed/tapped above top_ma without closing below top_ma
    tap_closes = list(uptrend) + [128.0, 129.0, 130.0, 131.0]
    ok_tap, _ = check_15m_below_mas(
        tap_closes,
        ema_series(tap_closes, 10),
        dema_series(tap_closes, 20),
        ema_series(tap_closes, 50),
        ema_series(tap_closes, 200),
        end_exclusive=len(tap_closes),
        lows=[c - 2.0 for c in tap_closes],
    )
    assert ok_tap is False


def test_precalculated_armed_triggers_and_instant_ws_execution(tmp_path: Path) -> None:
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, VolumetricOBConfig
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side, Side
    from zerodha_bot.ws_feed import LiveTick

    class _MockWSBroker(BrokerClient):
        def __init__(self, bars_by_tok: dict[int, list[Bar1m]], fut_bars: list[Bar1m]) -> None:
            self._bars_by_tok = bars_by_tok
            self._fut_bars = fut_bars
            self.orders: list[OrderRequest] = []
            self.subscribed: list[int] = []
            self.tick_cb = None

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, spec) -> FuturesContract:
            return FuturesContract("NIFTY26DECFUT", 999, "NFO", "NIFTY", date(2026, 12, 31), 65, 24350.0, 500000, 4000000)

        def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
            return _bull_snapshot(spot=24290.0, fut=24350.0, atm=24350.0)

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            if instrument_token == 999:
                return list(self._fut_bars[-lookback_bars:])
            return list(self._bars_by_tok.get(instrument_token, [])[-lookback_bars:])

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return 112.0

        def place_order(self, request: OrderRequest) -> OrderResult:
            self.orders.append(request)
            if request.order_type in (OrderType.SL, OrderType.SLM):
                return OrderResult("SL-1", OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)
            return OrderResult("ORD-1", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, request.price or 112.0, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            return True

        def cancel_order(self, order_id: str) -> bool:
            return True

        def get_order_status(self, order_id: str) -> OrderResult | None:
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def get_net_positions(self) -> dict[str, int]:
            return {}

        def get_available_margin(self) -> float:
            return 200_000.0

        def ensure_ws_subscribed(self, tokens: list[int]) -> None:
            self.subscribed = list(tokens)

        def set_ws_tick_callback(self, callback) -> None:
            self.tick_cb = callback

        def get_forming_1m_bar(self, instrument_token: int) -> Bar1m | None:
            # Simulate live forming 1m bar volume surge on ATM (101)
            if instrument_token == 101:
                return Bar1m(datetime(2026, 12, 1, 10, 30), 94.0, 112.0, 94.0, 111.0, volume=10_000)
            return None

    fut_closes = [24200.0 + i * 2.5 for i in range(40)]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [12_000])
    # ATM (101) and ITM (102) both sitting below MAs for 15 mins (not yet crossed!)
    base_15 = [99.0 - i * 0.4 for i in range(15)]
    armed_closes = [102.0] * 185 + base_15
    armed_bars = _make_bars_from_closes(armed_closes, volumes=[5_000] * len(armed_closes))

    broker = _MockWSBroker({101: armed_bars, 102: armed_bars}, fut_bars)
    cfg = BotConfig(
        mode=BotMode.LIVE,
        use_simulated_feed=False,
        underlyings=["NIFTY"],
        db_path=str(tmp_path / "bot.sqlite"),
        enable_broker_sl_order=False,
        strategy=StrategyConfig(
            entry_mode="STAGE2_MA",
            exit_mode="CHANDELIER",
            expiry_filter_enabled=False,
            rsi_bull_max=100.0,
            pcr_bull_min=1.0,
            option_volume_surge_multiplier=1.5,
        ),
        volumetric_ob=VolumetricOBConfig(enabled=False, mode="OFF"),
    )
    bot = TradingBot(cfg, broker=broker)
    try:
        # Cycle 1: price hasn't crossed top_ma yet -> arms ATM (101) & ITM (102)
        rep = bot.run_cycle(override_now=datetime(2026, 12, 1, 10, 30))
        assert rep.orders_opened == 0
        assert 101 in broker.subscribed and 102 in broker.subscribed
        assert len(bot._armed_triggers["NIFTY"]) == 2
        atm_trig = bot._armed_triggers["NIFTY"][0]
        assert atm_trig.contract.strike == 24350.0  # priority 0 = ATM

        # Incoming live WebSocket tick crosses trigger_price -> wakes main thread & executes Marketable LIMIT immediately!
        tick_price = atm_trig.trigger_price + 2.0
        broker.tick_cb(LiveTick(101, tick_price, 100_000, 300_000, tick_price - 0.5, tick_price + 0.5, datetime.now()))
        assert bot._trigger_wake_event.is_set() is True

        opened = bot._process_pending_ws_triggers(override_now=datetime(2026, 12, 1, 10, 30, 5))
        assert opened == 1
        assert len(bot.open_positions) == 1
        assert bot.open_positions[0].strike == 24350.0
        assert broker.orders[0].order_type == OrderType.LIMIT  # Marketable LIMIT
        assert "NIFTY" not in bot._armed_triggers  # Disarmed after entry!
    finally:
        bot.close()


def test_trailing_sl_10_pct_post_15_pct_and_ema10_close_exit() -> None:
    from zerodha_bot.execution import estimate_zerodha_option_charges

    cfg = StrategyConfig(exit_mode="CHANDELIER", partial_tp_trigger_pct=25.0, partial_tp_book_pct=50.0)  # legacy Chandelier mode
    assert cfg.stop_loss_pct == 12.0
    assert cfg.breakeven_trigger_pct == 4.0
    assert cfg.trailing_trigger_pct == 12.0
    strat = OptionBuyingStrategy(cfg)

    pos = Position(
        position_id="POS-3",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24350CE",
        exchange="NFO",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        quantity=65,
        lot_size=65,
        initial_quantity=65,
        entry_price=150.0,
        current_price=150.0,
        stop_loss=132.0,  # -12% initial SL
        target=165.0,
        highest_price=150.0,
        trailing_active=False,
        opened_at=datetime.now(),
        entry_order_id="ORD-3",
    )
    # Phase 1 (< +4%): At +2% (153.0), SL trails HWM = 153 * 0.88 = 134.65
    assert strat.check_exit(pos, 153.0, []) is None
    assert pos.trailing_active is False
    assert pos.stop_loss == 134.65

    # Phase 2 (+4% = +6 pts -> 156.0): Locks brokerage-recovered breakeven (150 + charges/unit + 1.0 = ~152.00)
    assert strat.check_exit(pos, 156.0, []) is None
    assert pos.trailing_active is False  # Cushion held until +12% / +15 pts
    assert pos.stop_loss > 151.5
    net_at_be = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(
        pos.entry_price, pos.stop_loss, pos.quantity
    )
    assert net_at_be > 0.0  # Brokerage + slippage buffer fully recovered!

    # Normal dip to 153.5 survives inside the breakeven cushion!
    assert strat.check_exit(pos, 153.5, []) is None

    # Phase 3 (+12% capped at 15 pts -> 165.0): Trailing activates!
    assert strat.check_exit(pos, 165.0, []) is None
    assert pos.trailing_active is True

    # Price rallies to 190.0 -> SL trails to max(be_sl, 190 * 0.90 = 171.0)
    assert strat.check_exit(pos, 190.0, []) is None
    assert pos.stop_loss == 171.0

    # Pullback to 170.5 -> TRAILING_SL exits full position
    assert strat.check_exit(pos, 170.5, []) == "TRAILING_SL"

    # Expensive ₹300 option checks min(%, pts) caps: BE triggers at +8 pts (308), Chandelier at +15 pts (315)
    pos_300 = Position(
        position_id="POS-300",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24200CE",
        exchange="NFO",
        expiry=date(2026, 12, 3),
        strike=24200.0,
        option_type=OptionType.CE,
        quantity=65,
        lot_size=65,
        initial_quantity=65,
        entry_price=300.0,
        current_price=300.0,
        stop_loss=280.0,  # capped at 20 pts, not 36 pts!
        target=315.0,
        highest_price=300.0,
        trailing_active=False,
        opened_at=datetime.now(),
        entry_order_id="ORD-300",
    )
    assert strat.check_exit(pos_300, 308.0, []) is None  # +8 pts triggers BE (< 4% = 12 pts)
    assert pos_300.stop_loss > 301.5 and pos_300.stop_loss < 303.5
    assert strat.check_exit(pos_300, 315.0, []) is None  # +15 pts triggers Chandelier (< 12% = 36 pts)
    assert pos_300.trailing_active is True

    # Separate check: EXIT_EMA10_MODE defaults to OFF (does NOT exit on 1m close < EMA10)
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
    assert strat.check_exit(pos_ema, 104.0, bars_below_ema10) is None

    # When EXIT_EMA10_MODE="PRE_TRAILING", cuts weak trades before +15% but ignores EMA10 once Chandelier activates
    strat_pre = OptionBuyingStrategy(StrategyConfig(exit_mode="CHANDELIER", exit_ema10_mode="PRE_TRAILING"))
    assert strat_pre.check_exit(pos_ema, 104.0, bars_below_ema10) == "OPT_1M_BELOW_EMA10"

    # Chandelier Trail + Breakeven Lock + Multi-lot TP1
    # First 17 bars are pre-entry (even with high=136 before entry, since_ts ignores pre-entry highs!)
    bars_chand = [
        Bar1m(
            timestamp=datetime(2026, 12, 1, 10, 0) + timedelta(minutes=i),
            open=100.0 + i * 2.0,
            high=102.0 + i * 2.0,  # steady ~4pt range -> ATR ~ 4.0
            low=98.0 + i * 2.0,
            close=101.0 + i * 2.0,
            volume=10_000,
        )
        for i in range(18)  # ends at 10:17
    ]
    pos_chand = Position(
        position_id="POS-CHAND",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24350CE",
        exchange="NFO",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        quantity=195,  # 3 lots * 65
        lot_size=65,
        initial_quantity=195,
        entry_price=100.0,
        current_price=100.0,
        stop_loss=80.0,
        target=115.0,
        highest_price=100.0,
        trailing_active=False,
        opened_at=datetime(2026, 12, 1, 10, 18),
        entry_order_id="ORD-CHAND",
    )
    strat_chand = OptionBuyingStrategy(
        StrategyConfig(exit_mode="CHANDELIER", partial_tp_trigger_pct=25.0, partial_tp_book_pct=0.0)
    )
    # At +16% (116.0), Breakeven + Chandelier activate; 116 - 2*4 = 108 >= 102 breakeven floor
    assert strat_chand.check_exit(pos_chand, 116.0, bars_chand) is None
    assert pos_chand.trailing_active is True
    assert 102.0 <= pos_chand.stop_loss < 116.0

    # At +26% (126.0 >= 25% TP1), check_partial_tp recommends selling 1 lot (65 of 195)
    assert strat_chand.check_partial_tp(pos_chand, 126.0) == 65

    # Above +30% (140.0), Chandelier tightens from k=2.0 to k=1.2 -> tighter SL (~140 - 1.2*4 = 135.2)
    assert strat_chand.check_exit(pos_chand, 140.0, bars_chand) is None
    assert pos_chand.stop_loss >= 134.0
    assert strat_chand.check_exit(pos_chand, pos_chand.stop_loss - 0.5, bars_chand) == "TRAILING_SL"


def test_tuned_defaults_and_strategy_diagnostic_messages() -> None:
    cfg = StrategyConfig()
    assert cfg.min_confidence == 0.55
    assert cfg.option_volume_surge_multiplier == 1.2
    assert cfg.crossover_lookback_bars == 6
    assert cfg.stage1_bias_mode == "DUAL"

    strat = OptionBuyingStrategy(StrategyConfig(rsi_bull_max=100.0, pcr_bull_min=1.0))
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    # Too few futures bars
    assert strat.evaluate(spec, _make_bars_from_closes([24000.0] * 5), _bull_snapshot(), {}) is None
    assert "FutBars=" in strat.last_diagnostic

    # Mixed Stage 1 (score below 0.55) in STRICT mode
    strat_strict = OptionBuyingStrategy(StrategyConfig(rsi_bull_max=100.0, pcr_bull_min=1.0, stage1_bias_mode="STRICT"))
    flat_fut = _make_bars_from_closes([24350.0] * 30)
    mixed_snap = _bull_snapshot(spot=24360.0, fut=24340.0, atm=24350.0)
    assert strat_strict.evaluate(spec, flat_fut, mixed_snap, {}) is None
    assert strat_strict.last_diagnostic.startswith("Stage1:")
    assert "< 0.55" in strat_strict.last_diagnostic

    # Strong Stage 1 + Stage 2 OptVol below 1.2x -> logs exact OptVol failure
    fut_closes = [24200.0 + i * 2.5 for i in range(40)]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [11_000])
    bull_snap = _bull_snapshot(spot=24290.0, fut=fut_closes[-1], atm=24350.0)
    opt_closes = [100.0] * 195 + [98.0, 97.0, 96.0, 96.0, 99.0, 106.0, 115.0, 125.0]
    low_vol_bars = _make_bars_from_closes(opt_closes, volumes=[5_000] * (len(opt_closes) - 1) + [5_200])
    assert strat.evaluate(spec, fut_bars, bull_snap, {101: low_vol_bars}) is None
    assert "Stage2:" in strat.last_diagnostic
    assert "OptVol(" in strat.last_diagnostic


def test_dual_side_stage2_allows_ce_even_when_pcr_bearish() -> None:
    """In default DUAL mode, CE triggers & entries fire even if lagging Stage 1 favors BEARISH_PE."""
    spec = DEFAULT_UNDERLYINGS["NIFTY"]
    strat = OptionBuyingStrategy(StrategyConfig())  # stage1_bias_mode="DUAL"

    # Downtrending futures so Stage 1 scores BEARISH_PE > BULLISH_CE (PCR=0.80, Fut < VWAP)
    fut_closes = [24450.0 - i * 2.0 for i in range(40)]
    fut_bars = _make_bars_from_closes(fut_closes, volumes=[10_000] * 39 + [12_000])
    snap = _bull_snapshot(spot=24350.0, fut=fut_closes[-1], atm=24350.0)
    # Make Put OI < Call OI so PCR < 0.85 (strongly bearish Stage 1)
    snap.puts[24350.0] = OptionQuote(
        tradingsymbol="NIFTY26DEC24350PE",
        instrument_token=201,
        exchange="NFO",
        underlying="NIFTY",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.PE,
        lot_size=75,
        ltp=120.0,
        bid=119.5,
        ask=120.5,
        oi=300_000,
        oi_change=-20_000,
        volume=80_000,
    )
    snap.calls[24350.0] = OptionQuote(
        tradingsymbol="NIFTY26DEC24350CE",
        instrument_token=101,
        exchange="NFO",
        underlying="NIFTY",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        lot_size=75,
        ltp=140.0,
        bid=139.5,
        ask=140.5,
        oi=900_000,
        oi_change=150_000,
        volume=80_000,
    )

    base_15 = [99.0 - i * 0.4 for i in range(15)]
    ce_breakout = _make_bars_from_closes(
        [102.0] * 185 + base_15 + [106.0],
        volumes=[5_000] * 200 + [10_000],
    )
    pe_flat = _make_bars_from_closes([100.0] * 201, volumes=[5_000] * 201)

    # CE crosses top-most MA and gets taken even though Stage 1 was BEARISH_PE!
    sig = strat.evaluate(spec, fut_bars, snap, {101: ce_breakout, 201: pe_flat})
    assert sig is not None
    assert sig.option_type == OptionType.CE
    assert sig.direction == SignalDirection.BULLISH_CE

    # prepare_armed_triggers arms BOTH CE and PE simultaneously when neither has broken out yet
    armed_bars = _make_bars_from_closes([102.0] * 185 + base_15, volumes=[5_000] * 200)
    armed = strat.prepare_armed_triggers(spec, fut_bars, snap, {101: armed_bars, 201: armed_bars})
    armed_types = {t.option_type for t in armed}
    assert armed_types == {OptionType.CE, OptionType.PE}


def test_expiry_filter_and_spot_range_spike_candidates() -> None:
    from datetime import time

    from zerodha_bot.config import load_config
    from zerodha_bot.option_chain import OptionChainAnalyzer, is_expiry_or_minus_one_day

    cfg = load_config()
    assert cfg.market_open_time == time(9, 15)
    assert cfg.expiry_day_no_new_entry_after == time(14, 30)
    assert cfg.underlyings == ["BANKNIFTY", "NIFTY", "SENSEX"]
    assert cfg.poll_interval_seconds == 5
    assert cfg.risk.max_open_positions == 3
    assert cfg.risk.lots_by_underlying == {"NIFTY": 4, "SENSEX": 6, "BANKNIFTY": 6}
    assert cfg.strategy.entry_mode == "MOMENTUM_SPIKE"
    assert cfg.strategy.exit_mode == "INR_PROFIT_STAIRCASE"
    assert cfg.strategy.chain_strikes_each_side == 13
    assert cfg.strategy.spot_strike_range_by_underlying == {
        "NIFTY": 200.0,
        "SENSEX": 1200.0,
        "BANKNIFTY": 1100.0,
    }
    assert cfg.risk.min_margin_buffer_inr == 1_000.0
    assert cfg.strategy.partial_tp_trigger_pct == 100.0
    assert cfg.strategy.partial_tp_book_pct == 50.0
    assert cfg.strategy.partial_tp2_trigger_pct == 120.0
    assert cfg.strategy.partial_tp2_book_pct == 50.0

    # Expiry day, Expiry - 1 day, and Friday -> Monday expiry
    assert is_expiry_or_minus_one_day(date(2026, 12, 29), date(2026, 12, 29)) is True
    assert is_expiry_or_minus_one_day(date(2026, 12, 28), date(2026, 12, 29)) is True
    assert is_expiry_or_minus_one_day(date(2026, 12, 25), date(2026, 12, 28)) is True  # Fri -> Mon
    assert is_expiry_or_minus_one_day(date(2026, 12, 28), date(2026, 12, 31)) is False  # 3d away

    # Strike range within ±200 of NIFTY spot (24350 -> 24150..24550)
    def _q(strike: float, ot: OptionType, ltp: float) -> OptionQuote:
        return OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(strike)}{ot.value}",
            instrument_token=int(strike) + (1 if ot == OptionType.CE else 2),
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 29),
            strike=strike,
            option_type=ot,
            lot_size=65,
            ltp=ltp,
            bid=ltp - 0.1,
            ask=ltp + 0.1,
            oi=500_000,
            oi_change=10_000,
            volume=50_000,
        )

    snap = OptionChainSnapshot(
        underlying="NIFTY",
        spot_price=24350.0,
        futures_price=24370.0,
        expiry=date(2026, 12, 29),
        atm_strike=24350.0,
        timestamp=datetime(2026, 12, 28, 10, 0),
        calls={
            24550.0: _q(24550.0, OptionType.CE, 42.0),   # within 200 -> keep
            24600.0: _q(24600.0, OptionType.CE, 30.0),   # 250 away -> exclude
            24350.0: _q(24350.0, OptionType.CE, 220.0),  # > 160 -> exclude
        },
        puts={
            24150.0: _q(24150.0, OptionType.PE, 38.0),   # within 200 -> keep
            24100.0: _q(24100.0, OptionType.PE, 25.0),   # 250 away -> exclude
        },
    )
    selected = OptionChainAnalyzer().select_spot_range_spike_candidates(
        snap, DEFAULT_UNDERLYINGS["NIFTY"], cfg.strategy
    )
    assert {(q.strike, q.option_type) for q in selected} == {
        (24550.0, OptionType.CE),
        (24150.0, OptionType.PE),
    }

    # SENSEX (±1200) and BANKNIFTY (±1100) ranges
    sx_calls = {81200.0: _q(81200.0, OptionType.CE, 40.0), 81300.0: _q(81300.0, OptionType.CE, 35.0)}
    sx_snap = OptionChainSnapshot("SENSEX", 80000.0, 80020.0, date(2026, 12, 29), 80000.0, datetime(2026, 12, 28, 10, 0), calls=sx_calls, puts={})
    sx_sel = OptionChainAnalyzer().select_spot_range_spike_candidates(sx_snap, DEFAULT_UNDERLYINGS["SENSEX"], cfg.strategy)
    assert [q.strike for q in sx_sel] == [81200.0]

    bn_puts = {50900.0: _q(50900.0, OptionType.PE, 45.0), 50800.0: _q(50800.0, OptionType.PE, 35.0)}
    bn_snap = OptionChainSnapshot("BANKNIFTY", 52000.0, 52030.0, date(2026, 12, 29), 52000.0, datetime(2026, 12, 28, 10, 0), calls={}, puts=bn_puts)
    bn_sel = OptionChainAnalyzer().select_spot_range_spike_candidates(bn_snap, DEFAULT_UNDERLYINGS["BANKNIFTY"], cfg.strategy)
    assert [q.strike for q in bn_sel] == [50900.0]


def test_rolling_1m_spike_tiers_and_entry_above_ema10() -> None:
    cfg = StrategyConfig()
    strat = OptionBuyingStrategy(cfg)
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    assert strat.required_spike_pct_for_base(19.5, cfg) is None
    assert strat.required_spike_pct_for_base(25.0, cfg) == 50.0
    assert strat.required_spike_pct_for_base(40.0, cfg) == 40.0
    assert strat.required_spike_pct_for_base(65.0, cfg) == 30.0
    assert strat.required_spike_pct_for_base(85.0, cfg) is None

    def _quote(tok: int, strike: float, ot: OptionType, ltp: float) -> OptionQuote:
        return OptionQuote(
            tradingsymbol=f"NIFTY26DEC{int(strike)}{ot.value}",
            instrument_token=tok,
            exchange="NFO",
            underlying="NIFTY",
            expiry=date(2026, 12, 29),
            strike=strike,
            option_type=ot,
            lot_size=65,
            ltp=ltp,
            bid=ltp - 0.2,
            ask=ltp,
            oi=500_000,
            oi_change=10_000,
            volume=50_000,
        )

    t0 = datetime(2026, 12, 28, 10, 0, 0)
    t1 = t0 + timedelta(seconds=60)
    bars_low = _make_bars_from_closes([26.0] * 15, start_dt=t0 - timedelta(minutes=15))

    # Tier 1: base=26.0 -> +46% (38.0) fails, +50% (39.0) triggers!
    q_ce = _quote(101, 24450.0, OptionType.CE, 38.0)
    snap = OptionChainSnapshot("NIFTY", 24350.0, 24360.0, date(2026, 12, 29), 24350.0, t1, calls={24450.0: q_ce}, puts={})
    strat.record_option_price(101, t0, 26.0)
    strat.record_option_price(101, t1, 38.0)
    assert strat.evaluate_momentum_spike(spec, snap, [q_ce], {101: bars_low}, now=t1, live_ltp_by_token={101: 38.0}) is None

    q_ce_hit = _quote(101, 24450.0, OptionType.CE, 39.0)
    strat.record_option_price(101, t1, 39.0)
    sig = strat.evaluate_momentum_spike(spec, snap, [q_ce_hit], {101: bars_low}, now=t1, live_ltp_by_token={101: 39.0})
    assert sig is not None
    assert sig.option_type == OptionType.CE
    assert sig.stop_loss == 26.0  # 10 EMA!

    # Tier 2 (40 -> +40% = 56) & Tier 3 (60 -> +30% = 78 PE)
    bars_pe = _make_bars_from_closes([60.0] * 15, start_dt=t0 - timedelta(minutes=15))
    q_pe = _quote(201, 24250.0, OptionType.PE, 78.0)
    strat.record_option_price(201, t0, 60.0)
    strat.record_option_price(201, t1, 78.0)
    sig_pe = strat.evaluate_momentum_spike(spec, snap, [q_pe], {201: bars_pe}, now=t1, live_ltp_by_token={201: 78.0})
    assert sig_pe is not None and sig_pe.option_type == OptionType.PE and sig_pe.stop_loss == 60.0

    # Reject if entry_price <= 10 EMA
    bars_high_ema = _make_bars_from_closes([85.0] * 15, start_dt=t0 - timedelta(minutes=15))
    assert strat.evaluate_momentum_spike(spec, snap, [q_pe], {201: bars_high_ema}, now=t1, live_ltp_by_token={201: 78.0}) is None
    assert "<=EMA10" in strat.last_diagnostic

    # Rolling 60s LOW test: option starts at 35.0 (t0), dips to 32.2 (t0+30s), spikes to 45.5 (t0+54s).
    # Point-to-point vs 35.0 would be only +30% (<40%), but vs rolling 60s low 32.2 it is +41.3% (>=40%) -> triggers!
    bars_dip = _make_bars_from_closes([33.0] * 15, start_dt=t0 - timedelta(minutes=15))
    q_dip = _quote(301, 24400.0, OptionType.CE, 45.5)
    strat.record_option_price(301, t0, 35.0)
    strat.record_option_price(301, t0 + timedelta(seconds=30), 32.2)
    strat.record_option_price(301, t0 + timedelta(seconds=54), 45.5)
    sig_dip = strat.evaluate_momentum_spike(
        spec,
        snap,
        [q_dip],
        {301: bars_dip},
        now=t0 + timedelta(seconds=54),
        live_ltp_by_token={301: 45.5},
    )
    assert sig_dip is not None
    assert sig_dip.metadata["base_price_1m"] == 32.2
    assert sig_dip.metadata["base_source"] == "rolling_low_window"
    assert sig_dip.metadata["move_pct"] >= 40.0

    # 70-second spike (within default 75s window) triggers cleanly; samples >= 75s old are excluded!
    bars_74 = _make_bars_from_closes([74.0] * 15, start_dt=t0 - timedelta(minutes=15))
    strat.record_option_price(302, t0, 74.0)
    strat.record_option_price(302, t0 + timedelta(seconds=12), 79.3)
    sig_70s = strat.evaluate_momentum_spike(
        spec,
        snap,
        [_quote(302, 24350.0, OptionType.PE, 101.7)],
        {302: bars_74},
        now=t0 + timedelta(seconds=70),
        live_ltp_by_token={302: 101.7},
    )
    assert sig_70s is not None and sig_70s.metadata["base_price_1m"] == 74.0

    sig_stale_excl = strat.evaluate_momentum_spike(
        spec,
        snap,
        [_quote(301, 24400.0, OptionType.CE, 42.0)],
        {301: bars_dip},
        now=t0 + timedelta(seconds=110),  # window is [t0+35s, t0+110s): only (t0+54s, 45.5) is in window -> bleed down
        live_ltp_by_token={301: 42.0},
    )
    assert sig_stale_excl is None
    assert "-7.7%" in strat.last_diagnostic

    # Overnight gap guard at 09:15:00: yesterday's 15:29 bar (40.0) must NOT trigger a 09:15:00 gap-up (60.0),
    # whereas an actual intraday move from today's 09:15:00 start (40.0 -> 56.0 at 09:15:05) triggers inside 09:15!
    yest_bars = _make_bars_from_closes([40.0] * 15, start_dt=datetime(2026, 12, 29, 15, 15))
    open_ts = datetime(2026, 12, 30, 9, 15, 0)
    q_gap = _quote(401, 24400.0, OptionType.CE, 60.0)
    strat.record_option_price(401, open_ts, 60.0)
    assert (
        strat.evaluate_momentum_spike(
            spec, snap, [q_gap], {401: yest_bars}, now=open_ts, live_ltp_by_token={401: 60.0}
        )
        is None
    )
    assert "Waiting1mBase" in strat.last_diagnostic

    strat.record_option_price(402, open_ts, 40.0)
    five_sec = open_ts + timedelta(seconds=5)
    strat.record_option_price(402, five_sec, 56.0)
    sig_915 = strat.evaluate_momentum_spike(
        spec,
        snap,
        [_quote(402, 24400.0, OptionType.CE, 56.0)],
        {402: yest_bars},
        now=five_sec,
        live_ltp_by_token={402: 56.0},
    )
    assert sig_915 is not None
    assert sig_915.metadata["base_price_1m"] == 40.0
    assert sig_915.metadata["base_source"] == "rolling_low_window"


def test_inr_profit_staircase_20ema_and_70pct_partial_tp() -> None:
    from zerodha_bot.execution import estimate_zerodha_option_charges

    cfg = StrategyConfig()  # INR_PROFIT_STAIRCASE, 70% @ +100%
    strat = OptionBuyingStrategy(cfg)

    # 4 lots NIFTY (260 qty) @ 50.0, initial 10 EMA SL = 42.0
    pos = Position(
        position_id="POS-STAIR",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24450CE",
        exchange="NFO",
        expiry=date(2026, 12, 29),
        strike=24450.0,
        option_type=OptionType.CE,
        quantity=260,
        lot_size=65,
        initial_quantity=260,
        entry_price=50.0,
        current_price=50.0,
        stop_loss=42.0,
        target=100.0,
        highest_price=50.0,
        trailing_active=False,
        opened_at=datetime(2026, 12, 28, 10, 0),
        entry_order_id="ORD-STAIR",
    )

    # Profit = 2080 (< 2500): SL remains at initial 10 EMA (42.0)
    bars_20 = _make_bars_from_closes([45.0] * 20)
    assert strat.check_exit(pos, 58.0, bars_20) is None
    assert pos.trailing_active is False
    assert pos.stop_loss == 42.0

    # Profit = 2600 (>= 2500): SL moves to cost + brokerage (>= 0 net PnL at SL)
    assert strat.check_exit(pos, 60.0, bars_20) is None
    assert pos.trailing_active is True
    assert pos.stop_loss > 50.0
    net_be = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(50.0, pos.stop_loss, 260)
    assert net_be >= 0.0

    # Profit = 3640 (> 3500, < 4500): SL locks +500 + brokerage
    assert strat.check_exit(pos, 64.0, bars_20) is None
    net_500 = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(50.0, pos.stop_loss, 260)
    assert 500.0 <= net_500 < 1000.0

    # Profit = 4160 (< 4500): stays locked at +500 + brokerage (requires +1000 step above 3500)
    assert strat.check_exit(pos, 66.0, bars_20) is None
    net_still_500 = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(50.0, pos.stop_loss, 260)
    assert 500.0 <= net_still_500 < 1000.0

    # Profit = 4680 (> 4500, < 5500): SL steps up to +1000 + brokerage
    assert strat.check_exit(pos, 68.0, bars_20) is None
    net_1000 = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(50.0, pos.stop_loss, 260)
    assert 1000.0 <= net_1000 < 1500.0

    # Profit = 5720 (> 5500): SL steps up to +1500 + brokerage when 20 EMA (45.0) is lower
    assert strat.check_exit(pos, 72.0, bars_20) is None
    net_1500 = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(50.0, pos.stop_loss, 260)
    assert 1500.0 <= net_1500 < 2000.0

    # At profit = 7800 (> 7500) with 20 EMA still below step SL: steps up to +2500 + brokerage;
    # when 20 EMA (66.0) is higher, SL jumps to max(locked SL, 20 EMA) = 66.0!
    assert strat.check_exit(pos, 80.0, bars_20) is None
    net_2500 = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(50.0, pos.stop_loss, 260)
    assert net_2500 >= 2500.0

    bars_20_high = _make_bars_from_closes([66.0] * 25)
    assert strat.check_exit(pos, 80.0, bars_20_high) is None
    assert pos.stop_loss == 66.0

    # At +100% (100.0): TP1 books ceil(4 * 0.50) = 2 lots (130 of 260), leaving 2 lots (130)
    assert strat.check_partial_tp(pos, 100.0) == 130
    pos.quantity = 130
    pos.partial_profit_booked = True

    # At +120% (110.0): TP2 books ceil(2 * 0.50) = 1 lot (65 of 130), leaving 1 lot (65)
    assert strat.check_partial_tp2(pos, 110.0) == 65
    pos.quantity = 65
    pos.tp2_profit_booked = True

    # Verify SENSEX/BANKNIFTY 6-lot two-stage rounding: ceil(6*0.5)=3 lots @ +100%, ceil(3*0.5)=2 lots @ +120%, leaving 1 lot!
    pos_bn = Position(
        position_id="POS-BN",
        underlying="BANKNIFTY",
        tradingsymbol="BANKNIFTY26DEC52000CE",
        exchange="NFO",
        expiry=date(2026, 12, 29),
        strike=52000.0,
        option_type=OptionType.CE,
        quantity=180,
        lot_size=30,
        initial_quantity=180,
        entry_price=50.0,
        current_price=100.0,
        stop_loss=60.0,
        target=100.0,
        highest_price=100.0,
        trailing_active=True,
        opened_at=datetime(2026, 12, 28, 10, 0),
        entry_order_id="ORD-BN",
    )
    assert strat.check_partial_tp(pos_bn, 100.0) == 90  # 3 lots of 30 booked, 3 remain
    pos_bn.quantity = 90
    pos_bn.partial_profit_booked = True
    assert strat.check_partial_tp2(pos_bn, 110.0) == 60  # 2 lots of 30 booked, 1 lot (30) remains!

    # Remaining 1 NIFTY lot keeps max(locked SL, 20 EMA) without ever moving SL down
    assert strat.check_exit(pos, 95.0, _make_bars_from_closes([60.0] * 25)) is None
    assert pos.stop_loss == 66.0
    assert strat.check_exit(pos, 98.0, _make_bars_from_closes([74.0] * 25)) is None
    assert pos.stop_loss == 74.0
    assert strat.check_exit(pos, 73.5, _make_bars_from_closes([74.0] * 25)) == "TRAILING_SL"


def test_bot_expiry_filter_and_multi_index_margin_gate(tmp_path: Path) -> None:
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, RiskConfig
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side

    class _MultiExpiryBroker(BrokerClient):
        def __init__(self, margin: float) -> None:
            self.margin = margin
            self.spot = {"NIFTY": 24350.0, "SENSEX": 80000.0, "BANKNIFTY": 52000.0}
            self.expiries = {
                "NIFTY": date(2026, 12, 29),      # Expiry - 1 -> SCAN
                "SENSEX": date(2026, 12, 28),     # Expiry Day -> SCAN
                "BANKNIFTY": date(2027, 1, 28),   # 31d away -> SKIP
            }
            self.ltp_ce = {"NIFTY": 60.0, "SENSEX": 60.0, "BANKNIFTY": 60.0}
            self.orders: list[OrderRequest] = []
            self.modified_qtys: list[tuple[str, int]] = []
            self.strikes_requested: dict[str, int] = {}

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, spec) -> FuturesContract:
            raise NotImplementedError

        def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
            sym = spec.symbol
            self.strikes_requested[sym] = strikes_each_side
            s = self.spot[sym]
            ltp = self.ltp_ce[sym]
            tok = {"NIFTY": 1001, "SENSEX": 2001, "BANKNIFTY": 3001}[sym]
            q = OptionQuote(
                tradingsymbol=f"{sym}DEC{int(s)}CE",
                instrument_token=tok,
                exchange=spec.fo_exchange,
                underlying=sym,
                expiry=self.expiries[sym],
                strike=s,
                option_type=OptionType.CE,
                lot_size=spec.lot_size,
                ltp=ltp,
                bid=ltp - 0.5,
                ask=ltp,
                oi=500_000,
                oi_change=10_000,
                volume=50_000,
            )
            return OptionChainSnapshot(sym, s, s, self.expiries[sym], s, datetime(2026, 12, 28, 10, 0), calls={s: q}, puts={})

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            return _make_bars_from_closes([60.0] * 25, start_dt=datetime(2026, 12, 28, 9, 15))

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return 78.0

        def place_order(self, request: OrderRequest) -> OrderResult:
            self.orders.append(request)
            oid = f"ORD-{len(self.orders)}"
            if request.order_type in (OrderType.SL, OrderType.SLM):
                return OrderResult(oid, OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)
            sym = "NIFTY" if request.tradingsymbol.startswith("NIFTY") else "SENSEX"
            px = self.ltp_ce[sym] if request.side == Side.SELL else 78.0
            return OrderResult(oid, OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, px, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            if quantity > 0:
                self.modified_qtys.append((order_id, quantity))
            return True

        def cancel_order(self, order_id: str) -> bool:
            return True

        def get_order_status(self, order_id: str) -> OrderResult | None:
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def get_net_positions(self) -> dict[str, int]:
            return {sym: 100 for sym in ("NIFTYDEC24350CE", "SENSEXDEC80000CE")}

        def get_available_margin(self) -> float:
            return self.margin

    # Give margin = 50,000 so BOTH NIFTY and SENSEX (expiring/exp-1) open 1 position each; BANKNIFTY skipped by expiry!
    broker = _MultiExpiryBroker(margin=50_000.0)
    cfg = BotConfig(
        mode=BotMode.LIVE,
        use_simulated_feed=False,
        underlyings=["NIFTY", "SENSEX", "BANKNIFTY"],
        db_path=str(tmp_path / "bot.sqlite"),
        risk=RiskConfig(),
        strategy=StrategyConfig(),
    )
    bot = TradingBot(cfg, broker=broker)
    try:
        t0 = datetime(2026, 12, 28, 10, 0, 0)
        t1 = datetime(2026, 12, 28, 10, 1, 0)
        r0 = bot.run_cycle(override_now=t0)
        assert r0.orders_opened == 0
        assert broker.strikes_requested == {"NIFTY": 13, "SENSEX": 13, "BANKNIFTY": 13}

        # +30% jump on 60 base -> 78 on all 3; only NIFTY & SENSEX pass expiry filter and both open 1 each!
        broker.ltp_ce = {"NIFTY": 78.0, "SENSEX": 78.0, "BANKNIFTY": 78.0}
        r1 = bot.run_cycle(override_now=t1)
        assert r1.orders_opened == 2
        assert {p.underlying for p in bot.open_positions} == {"NIFTY", "SENSEX"}
        assert {p.quantity for p in bot.open_positions} == {260, 120}
        # Entry orders are MARKET, followed immediately by resting broker SL at 10 EMA (60.0)
        entry_orders = [o for o in broker.orders if o.order_type == OrderType.MARKET]
        sl_orders = [o for o in broker.orders if o.order_type == OrderType.SL]
        assert len(entry_orders) == 2 and len(sl_orders) == 2
        assert all(s.trigger_price == 60.0 for s in sl_orders)

        # At +100% (156.0): TP1 books ceil(4*0.5)=2 NIFTY lots (rem 130) and ceil(6*0.5)=3 SENSEX lots (rem 60)
        broker.ltp_ce = {"NIFTY": 156.0, "SENSEX": 156.0, "BANKNIFTY": 60.0}
        bot.run_cycle(override_now=datetime(2026, 12, 28, 10, 2, 0))
        qty_by_sym = {p.underlying: p.quantity for p in bot.open_positions}
        assert qty_by_sym == {"NIFTY": 130, "SENSEX": 60}

        # At +120% (171.6): TP2 books ceil(2*0.5)=1 NIFTY lot (rem 65=1 lot) and ceil(3*0.5)=2 SENSEX lots (rem 20=1 lot)
        broker.ltp_ce = {"NIFTY": 171.6, "SENSEX": 171.6, "BANKNIFTY": 60.0}
        bot.run_cycle(override_now=datetime(2026, 12, 28, 10, 3, 0))
        qty_by_sym_after = {p.underlying: p.quantity for p in bot.open_positions}
        assert qty_by_sym_after == {"NIFTY": 65, "SENSEX": 20}
        assert [q for _, q in broker.modified_qtys[-2:]] == [65, 20]
    finally:
        bot.close()

    # Available margin < entry*qty + 1000 buffer blocks entry cleanly (260*78=20,280; 21,000 < 21,280!)
    low_broker = _MultiExpiryBroker(margin=21_000.0)
    bot_low = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["NIFTY"],
            db_path=str(tmp_path / "bot_low.sqlite"),
            risk=RiskConfig(),
            strategy=StrategyConfig(),
        ),
        broker=low_broker,
    )
    try:
        bot_low.run_cycle(override_now=datetime(2026, 12, 28, 10, 0, 0))
        low_broker.ltp_ce["NIFTY"] = 78.0
        r_low = bot_low.run_cycle(override_now=datetime(2026, 12, 28, 10, 1, 0))
        assert r_low.orders_opened == 0
        assert len(bot_low.open_positions) == 0
    finally:
        bot_low.close()


def test_lowest_margin_strike_and_banknifty_nifty_sensex_margin_cascade(tmp_path: Path) -> None:
    """
    Verify:
    1. Multiple qualifying spikes within the same index pick the lowest-margin strike.
    2. Across indices, priority is BANKNIFTY -> NIFTY -> SENSEX with live margin recalculation.
    """
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, RiskConfig
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side

    # 1. Lowest-margin contract wins inside NIFTY even if the pricier strike had higher % gain
    cfg = StrategyConfig()
    strat = OptionBuyingStrategy(cfg)
    spec = DEFAULT_UNDERLYINGS["NIFTY"]
    t0 = datetime(2026, 12, 28, 10, 0, 0)
    t1 = t0 + timedelta(seconds=60)

    q_expensive = OptionQuote("NIFTYDEC24300CE", 101, "NFO", "NIFTY", date(2026, 12, 29), 24300.0, OptionType.CE, 65, 65.0, 64.8, 65.0, 500_000, 10_000, 50_000)
    q_cheaper = OptionQuote("NIFTYDEC24450CE", 102, "NFO", "NIFTY", date(2026, 12, 29), 24450.0, OptionType.CE, 65, 40.0, 39.8, 40.0, 500_000, 10_000, 50_000)
    snap = OptionChainSnapshot("NIFTY", 24350.0, 24360.0, date(2026, 12, 29), 24350.0, t1, calls={24300.0: q_expensive, 24450.0: q_cheaper}, puts={})

    # 24300CE jumped +62.5% (40 -> 65); 24450CE jumped +53.8% (26 -> 40). 24450CE requires lower margin -> wins!
    bars_exp = _make_bars_from_closes([40.0] * 15, start_dt=t0 - timedelta(minutes=15))
    bars_cheap = _make_bars_from_closes([26.0] * 15, start_dt=t0 - timedelta(minutes=15))
    strat.record_option_price(101, t0, 40.0)
    strat.record_option_price(102, t0, 26.0)
    sig = strat.evaluate_momentum_spike(
        spec,
        snap,
        [q_expensive, q_cheaper],
        {101: bars_exp, 102: bars_cheap},
        now=t1,
        live_ltp_by_token={101: 65.0, 102: 40.0},
    )
    assert sig is not None
    assert sig.contract.tradingsymbol == "NIFTYDEC24450CE"
    assert sig.entry_price == 40.0

    # 2. Priority order BANKNIFTY -> NIFTY -> SENSEX with static/lagging broker margin capped sequentially
    class _CascadeBroker(BrokerClient):
        def __init__(self, initial_margin: float) -> None:
            self.initial_margin = initial_margin
            self.ltp_val = 60.0
            self.entry_sequence: list[str] = []

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, s) -> FuturesContract:
            raise NotImplementedError

        def get_weekly_option_chain(self, s, strikes_each_side: int = 8) -> OptionChainSnapshot:
            spot_map = {"BANKNIFTY": 52000.0, "NIFTY": 24350.0, "SENSEX": 80000.0}
            tok_map = {"BANKNIFTY": 3001, "NIFTY": 1001, "SENSEX": 2001}
            sp = spot_map[s.symbol]
            q = OptionQuote(
                f"{s.symbol}DEC{int(sp)}CE",
                tok_map[s.symbol],
                s.fo_exchange,
                s.symbol,
                date(2026, 12, 28),
                sp,
                OptionType.CE,
                s.lot_size,
                self.ltp_val,
                self.ltp_val - 0.1,
                self.ltp_val,
                500_000,
                10_000,
                50_000,
            )
            return OptionChainSnapshot(s.symbol, sp, sp, date(2026, 12, 28), sp, datetime(2026, 12, 28, 10, 0), calls={sp: q}, puts={})

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            return _make_bars_from_closes([60.0] * 25, start_dt=datetime(2026, 12, 28, 9, 15))

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return self.ltp_val

        def place_order(self, request: OrderRequest) -> OrderResult:
            if request.order_type == OrderType.MARKET and request.side == Side.BUY:
                self.entry_sequence.append(request.tradingsymbol)
                return OrderResult("E-1", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, self.ltp_val, datetime.now(), request.tag)
            return OrderResult("SL-1", OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            return True

        def cancel_order(self, order_id: str) -> bool:
            return True

        def get_order_status(self, order_id: str) -> OrderResult | None:
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def get_net_positions(self) -> dict[str, int]:
            return {}

        def get_available_margin(self) -> float:
            # Intentionally static (simulating lagged broker margins API) so cycle_margin_floor enforces cascade!
            return self.initial_margin

    # Even if UNDERLYINGS is reversed in config, priority is BANKNIFTY -> NIFTY -> SENSEX.
    # Margin = 33,000: BANKNIFTY costs 180*78=14,040 (+1000<=33,000) -> enters! Rem=18,960.
    # NIFTY costs 260*78=20,280 (+1000=21,280 > 18,960) -> skipped!
    # SENSEX costs 120*78=9,360 (+1000=10,360 <= 18,960) -> enters!
    br1 = _CascadeBroker(initial_margin=33_000.0)
    bot1 = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["SENSEX", "NIFTY", "BANKNIFTY"],
            db_path=str(tmp_path / "cascade1.sqlite"),
            risk=RiskConfig(),
            strategy=StrategyConfig(),
        ),
        broker=br1,
    )
    try:
        bot1.run_cycle(override_now=datetime(2026, 12, 28, 10, 0, 0))
        br1.ltp_val = 78.0
        rep1 = bot1.run_cycle(override_now=datetime(2026, 12, 28, 10, 1, 0))
        assert rep1.orders_opened == 2
        assert br1.entry_sequence == ["BANKNIFTYDEC52000CE", "SENSEXDEC80000CE"]
    finally:
        bot1.close()

    # With 45,000 margin: all 3 enter in exact priority order BANKNIFTY -> NIFTY -> SENSEX
    br2 = _CascadeBroker(initial_margin=45_000.0)
    bot2 = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["SENSEX", "NIFTY", "BANKNIFTY"],
            db_path=str(tmp_path / "cascade2.sqlite"),
            risk=RiskConfig(),
            strategy=StrategyConfig(),
        ),
        broker=br2,
    )
    try:
        bot2.run_cycle(override_now=datetime(2026, 12, 28, 10, 0, 0))
        br2.ltp_val = 78.0
        rep2 = bot2.run_cycle(override_now=datetime(2026, 12, 28, 10, 1, 0))
        assert rep2.orders_opened == 3
        assert br2.entry_sequence == ["BANKNIFTYDEC52000CE", "NIFTYDEC24350CE", "SENSEXDEC80000CE"]
    finally:
        bot2.close()


def test_ws_peak_staircase_and_reconciled_broker_sl_notification(tmp_path: Path) -> None:
    """
    Verify:
    1. Intrabar WebSocket peak (> +3500 INR) wakes main thread and locks +500 staircase SL even if LTP pulls back before poll.
    2. When the resting broker SL fills between cycles (`BROKER_SL_HIT`), bot sends the EXIT Telegram notification.
    """
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, RiskConfig
    from zerodha_bot.execution import estimate_zerodha_option_charges
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side
    from zerodha_bot.notifier import Notifier
    from zerodha_bot.ws_feed import LiveTick

    class _CaptureNotifier(Notifier):
        def __init__(self) -> None:
            self.messages: list[tuple[str, str]] = []

        def send(self, title: str, message: str) -> bool:
            self.messages.append((title, message))
            return True

    class _WsSpikeBroker(BrokerClient):
        def __init__(self) -> None:
            self.ltp_val = 57.6
            self.net_qty = 0
            self.sl_filled = False
            self.sl_fill_px = 77.3
            self.modified_sl: list[float] = []

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, spec) -> FuturesContract:
            raise NotImplementedError

        def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
            q = OptionQuote(
                "BANKNIFTY26DEC63800CE",
                3001,
                "NFO",
                "BANKNIFTY",
                date(2026, 12, 29),
                63800.0,
                OptionType.CE,
                30,
                self.ltp_val,
                self.ltp_val - 0.1,
                self.ltp_val,
                500_000,
                10_000,
                50_000,
            )
            return OptionChainSnapshot(
                "BANKNIFTY",
                63340.0,
                63350.0,
                date(2026, 12, 29),
                63300.0,
                datetime(2026, 12, 28, 14, 42),
                calls={63800.0: q},
                puts={},
            )

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            return _make_bars_from_closes([57.8] * 25, start_dt=datetime(2026, 12, 28, 14, 15))

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return self.ltp_val

        def place_order(self, request: OrderRequest) -> OrderResult:
            if request.order_type in (OrderType.SL, OrderType.SLM):
                return OrderResult("SL-ORD-1", OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)
            if request.side == Side.BUY:
                self.net_qty = request.quantity
                return OrderResult("ENT-ORD-1", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, 74.09, datetime.now(), request.tag)
            self.net_qty = 0
            return OrderResult("EX-ORD-1", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, self.ltp_val, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            if trigger_price > 0:
                self.modified_sl.append(trigger_price)
            return True

        def cancel_order(self, order_id: str) -> bool:
            return True

        def get_order_status(self, order_id: str) -> OrderResult | None:
            if order_id == "SL-ORD-1" and self.sl_filled:
                return OrderResult("SL-ORD-1", OrderStatus.COMPLETE, "BANKNIFTY26DEC63800CE", Side.SELL, OrderType.SL, 180, self.sl_fill_px, datetime.now())
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def get_net_positions(self) -> dict[str, int]:
            return {"BANKNIFTY26DEC63800CE": self.net_qty} if self.net_qty > 0 else {}

        def get_available_margin(self) -> float:
            return 100_000.0

    notifier = _CaptureNotifier()
    broker = _WsSpikeBroker()
    bot = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["BANKNIFTY"],
            db_path=str(tmp_path / "ws_peak.sqlite"),
            risk=RiskConfig(),
            strategy=StrategyConfig(),
        ),
        broker=broker,
        notifier=notifier,
    )
    try:
        # 1. Establish base & trigger +34% spike entry @ 74.09 (180 qty)
        bot.run_cycle(override_now=datetime(2026, 12, 28, 14, 41, 30))
        broker.ltp_val = 77.1
        bot.run_cycle(override_now=datetime(2026, 12, 28, 14, 42, 26))
        assert len(bot.open_positions) == 1
        pos = bot.open_positions[0]

        # 2. Intrabar WebSocket flashes to 93.75 (+3538.80 > 3500!) then pulls back to 90.0 before poll
        bot._on_ws_tick(LiveTick(3001, 93.75, 100_000, 500_000, 93.7, 93.8, datetime(2026, 12, 28, 14, 56, 1)))
        assert bot._trigger_wake_event.is_set()
        broker.ltp_val = 90.0  # pulled back to +2863.80 before cycle runs!
        bot.run_cycle(override_now=datetime(2026, 12, 28, 14, 56, 4))

        assert pos.highest_price == 93.75
        net_locked = (pos.stop_loss - pos.entry_price) * pos.quantity - estimate_zerodha_option_charges(pos.entry_price, pos.stop_loss, pos.quantity)
        assert net_locked >= 500.0
        assert broker.modified_sl[-1] == pos.stop_loss

        # 3. Broker SL order fills between cycles -> reconciliation must send EXIT Telegram notification!
        broker.net_qty = 0
        broker.sl_filled = True
        broker.sl_fill_px = pos.stop_loss
        broker.ltp_val = 65.0  # normal quote pullback (avoid synthetic re-entry on 57.8 fallback bar)
        rep = bot.run_cycle(override_now=datetime(2026, 12, 28, 15, 0, 14))
        assert rep.orders_closed == 1
        assert len(bot.open_positions) == 0
        exit_alerts = [(t, m) for t, m in notifier.messages if t == "EXIT BANKNIFTY"]
        assert len(exit_alerts) == 1
        assert "BROKER_SL_HIT" in exit_alerts[0][1]
    finally:
        bot.close()


def test_manual_sl_removal_override_and_manual_exit_fill_pnl(tmp_path: Path) -> None:
    """
    Verify:
    1. If user cancels the broker SL order in Kite, bot enters `manual_override` mode, persists it,
       does NOT re-place an SL order, and does NOT auto-exit on SL or TP.
    2. When user exits manually in Kite (and even if cancel_order fails on expired/cancelled SL),
       reconcile does NOT crash and calculates realized PnL from the actual manual exit fill price.
    """
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, RiskConfig
    from zerodha_bot.execution import estimate_zerodha_option_charges
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side
    from zerodha_bot.notifier import Notifier
    from zerodha_bot.storage import BotStorage

    class _CaptureNotifier(Notifier):
        def __init__(self) -> None:
            self.messages: list[tuple[str, str]] = []

        def send(self, title: str, message: str) -> bool:
            self.messages.append((title, message))
            return True

    class _ManualOverrideBroker(BrokerClient):
        def __init__(self) -> None:
            self.ltp_val = 40.0
            self.net_qty = 0
            self.sl_status = OrderStatus.OPEN
            self.manual_exit_fill: OrderResult | None = None
            self.placed_orders: list[OrderRequest] = []
            self.modified_calls = 0

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, spec) -> FuturesContract:
            raise NotImplementedError

        def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
            q = OptionQuote(
                "BANKNIFTY26DEC62600CE",
                3002,
                "NFO",
                "BANKNIFTY",
                date(2026, 12, 29),
                62600.0,
                OptionType.CE,
                30,
                self.ltp_val,
                self.ltp_val - 0.1,
                self.ltp_val,
                500_000,
                10_000,
                50_000,
            )
            return OptionChainSnapshot(
                "BANKNIFTY",
                62600.0,
                62610.0,
                date(2026, 12, 29),
                62600.0,
                datetime(2026, 12, 29, 15, 10),
                calls={62600.0: q},
                puts={},
            )

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            return _make_bars_from_closes([40.0] * 25, start_dt=datetime(2026, 12, 29, 14, 40))

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return self.ltp_val

        def place_order(self, request: OrderRequest) -> OrderResult:
            self.placed_orders.append(request)
            if request.order_type in (OrderType.SL, OrderType.SLM):
                return OrderResult("SL-MAN-1", OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)
            if request.side == Side.BUY:
                self.net_qty = request.quantity
                return OrderResult("ENT-MAN-1", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, 56.0, datetime.now(), request.tag)
            self.net_qty = 0
            return OrderResult("EX-MAN-1", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, self.ltp_val, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            self.modified_calls += 1
            return True

        def cancel_order(self, order_id: str) -> bool:
            raise RuntimeError("Order cannot be canceled since this contract expired today at 3:30 PM.")

        def get_order_status(self, order_id: str) -> OrderResult | None:
            if order_id == "SL-MAN-1":
                return OrderResult("SL-MAN-1", self.sl_status, "BANKNIFTY26DEC62600CE", Side.SELL, OrderType.SL, 180, 40.0, datetime.now())
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def find_latest_exit_fill(self, tradingsymbol: str, since: datetime | None = None, target_qty: int = 0) -> OrderResult | None:
            return self.manual_exit_fill

        def get_net_positions(self) -> dict[str, int]:
            return {"BANKNIFTY26DEC62600CE": self.net_qty} if self.net_qty > 0 else {}

        def get_available_margin(self) -> float:
            return 100_000.0

    db_path = tmp_path / "manual_override.sqlite"
    notifier = _CaptureNotifier()
    broker = _ManualOverrideBroker()
    bot = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["BANKNIFTY"],
            db_path=str(db_path),
            risk=RiskConfig(),
            strategy=StrategyConfig(),
        ),
        broker=broker,
        notifier=notifier,
    )
    try:
        # 1. Open position on +40% spike (40 -> 56) before 14:50 expiry-day cutoff
        bot.run_cycle(override_now=datetime(2026, 12, 29, 14, 20, 0))
        broker.ltp_val = 56.0
        bot.run_cycle(override_now=datetime(2026, 12, 29, 14, 20, 30))
        assert len(bot.open_positions) == 1
        pos = bot.open_positions[0]
        assert pos.broker_sl_order_id == "SL-MAN-1"
        sl_orders_before = sum(1 for o in broker.placed_orders if o.order_type == OrderType.SL)
        assert sl_orders_before == 1

        # 2. User cancels SL order externally in Kite while still holding the position
        broker.sl_status = OrderStatus.CANCELLED
        broker.ltp_val = 15.0  # -7,380 unrealized (> -5,000 kill switch) AND < SL (40.0) -> must NOT kill-switch, auto-exit, or re-place SL!
        rep_ov = bot.run_cycle(override_now=datetime(2026, 12, 29, 14, 22, 0))
        assert len(bot.open_positions) == 1
        assert pos.manual_override is True
        assert pos.broker_sl_order_id is None
        assert rep_ov.kill_switch_active is False
        assert rep_ov.daily_pnl == 0.0
        assert sum(1 for o in broker.placed_orders if o.order_type == OrderType.SL) == 1
        assert any(t == "MANUAL OVERRIDE BANKNIFTY" for t, _ in notifier.messages)
        status_open = bot._format_status()
        assert "[MANUAL OVERRIDE]" in status_open
        assert "Bot Daily PnL: INR 0.00 (Realized Peak: INR 0.00 | Rolling Kill-Switch: INR -5000.00)" in status_open
        assert "Manual Override PnL (Separate, Excl. from Bot/Kill-Switch):" in status_open

        # Even if LTP bounces past +100% TP (110.0), manual override stays hands-off (no TP or SL placed)
        broker.ltp_val = 110.0
        bot.run_cycle(override_now=datetime(2026, 12, 29, 14, 23, 0))
        assert len(bot.open_positions) == 1
        assert pos.quantity == 180
        assert sum(1 for o in broker.placed_orders if o.order_type == OrderType.SL) == 1
        assert broker.modified_calls == 0

        # Verify manual_override persisted cleanly in SQLite
        store_chk = BotStorage(str(db_path))
        try:
            reloaded = store_chk.load_open_positions("live")
            assert len(reloaded) == 1 and reloaded[0].manual_override is True
        finally:
            store_chk.close()

        # 3. User exits manually in Kite at 95.50 (while quote shows 45.00), and stale cancel raises expired error ->
        #    bot MUST NOT crash, MUST calculate PnL at 95.50, and MUST track it separately from Bot PnL & Kill-Switch!
        broker.net_qty = 0
        broker.ltp_val = 45.0
        broker.sl_status = OrderStatus.OPEN  # test cancel_order RuntimeError path too
        broker.manual_exit_fill = OrderResult(
            "MAN-SELL-1",
            OrderStatus.COMPLETE,
            "BANKNIFTY26DEC62600CE",
            Side.SELL,
            OrderType.MARKET,
            180,
            95.50,
            datetime(2026, 12, 29, 15, 25, 0),
        )
        rep = bot.run_cycle(override_now=datetime(2026, 12, 29, 15, 31, 0))
        assert rep.orders_closed == 1
        assert len(bot.open_positions) == 0
        assert pos.exit_price == 95.50
        expected_charges = estimate_zerodha_option_charges(56.0, 95.50, 180)
        assert pos.realized_pnl == round((95.50 - 56.0) * 180 - expected_charges, 2)
        assert rep.daily_pnl == 0.0  # excluded from Bot PnL & Kill-Switch!
        daily = bot._storage.get_daily_summary(date(2026, 12, 29), "live")
        assert daily["realized_pnl"] == 0.0
        assert daily["manual_trades_closed"] == 1
        assert daily["manual_realized_pnl"] == pos.realized_pnl

        exit_alerts = [(t, m) for t, m in notifier.messages if t == "EXIT BANKNIFTY"]
        assert len(exit_alerts) == 1
        assert "95.50" in exit_alerts[0][1]
        assert "excluded from Bot PnL" in exit_alerts[0][1]

        bot.run_cycle(override_now=datetime(2026, 12, 29, 15, 41, 0))
        eod_alerts = [(t, m) for t, m in notifier.messages if t == "EOD SUMMARY 2026-12-29"]
        assert len(eod_alerts) == 1
        assert "Bot Realized PnL: INR 0.00" in eod_alerts[0][1]
        assert f"INR {pos.realized_pnl:.2f}" in eod_alerts[0][1]
    finally:
        bot.close()


def test_expiry_day_blocks_new_entries_after_1450_but_allows_expiry_minus_one(tmp_path: Path) -> None:
    """On an index's expiry day, block new entries after 14:30 while Expiry-1 index still trades until 15:30."""
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, RiskConfig
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side

    class _CutoffBroker(BrokerClient):
        def __init__(self) -> None:
            self.ltp_by_sym = {"BANKNIFTY": 60.0, "NIFTY": 60.0}
            self.exp_by_sym = {
                "BANKNIFTY": date(2026, 12, 29),  # Expiry TODAY -> blocked after 14:30
                "NIFTY": date(2026, 12, 30),      # Expiry - 1 -> allowed until 15:30
            }

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, spec) -> FuturesContract:
            raise NotImplementedError

        def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
            sym = spec.symbol
            spot = 62600.0 if sym == "BANKNIFTY" else 24350.0
            tok = 3010 if sym == "BANKNIFTY" else 1010
            ltp = self.ltp_by_sym[sym]
            q = OptionQuote(
                f"{sym}DEC{int(spot)}CE",
                tok,
                "NFO",
                sym,
                self.exp_by_sym[sym],
                spot,
                OptionType.CE,
                spec.lot_size,
                ltp,
                ltp - 0.1,
                ltp,
                500_000,
                10_000,
                50_000,
            )
            return OptionChainSnapshot(sym, spot, spot, self.exp_by_sym[sym], spot, datetime(2026, 12, 29, 14, 51), calls={spot: q}, puts={})

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            return _make_bars_from_closes([60.0] * 25, start_dt=datetime(2026, 12, 29, 14, 20))

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return 78.0

        def place_order(self, request: OrderRequest) -> OrderResult:
            if request.order_type in (OrderType.SL, OrderType.SLM):
                return OrderResult("SL-C", OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)
            return OrderResult("ENT-C", OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, 78.0, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            return True

        def cancel_order(self, order_id: str) -> bool:
            return True

        def get_order_status(self, order_id: str) -> OrderResult | None:
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def get_net_positions(self) -> dict[str, int]:
            return {"NIFTYDEC24350CE": 260}

        def get_available_margin(self) -> float:
            return 100_000.0

    br = _CutoffBroker()
    bot = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["BANKNIFTY", "NIFTY"],
            db_path=str(tmp_path / "exp_cutoff.sqlite"),
            risk=RiskConfig(),
            strategy=StrategyConfig(),
        ),
        broker=br,
    )
    try:
        bot.run_cycle(override_now=datetime(2026, 12, 29, 14, 30, 0))
        br.ltp_by_sym = {"BANKNIFTY": 78.0, "NIFTY": 78.0}
        rep = bot.run_cycle(override_now=datetime(2026, 12, 29, 14, 30, 30))
        # BANKNIFTY is expiring today (14:30:30 > 14:30) -> skipped; NIFTY expires tomorrow -> enters!
        assert rep.orders_opened == 1
        assert [p.underlying for p in bot.open_positions] == ["NIFTY"]
    finally:
        bot.close()


def test_live_ws_spike_subscription_and_instant_trigger(tmp_path: Path) -> None:
    """
    Verify:
    1. `run_cycle` subscribes all in-band MOMENTUM_SPIKE candidate tokens on WS.
    2. Live WS ticks update the 75s rolling low and fire instant entry before the next REST poll.
    """
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.config import BotConfig, RiskConfig
    from zerodha_bot.kite_adapter import BrokerClient
    from zerodha_bot.models import BotMode, OrderRequest, OrderResult, OrderStatus, OrderType, Side
    from zerodha_bot.ws_feed import LiveTick

    class _WsInstantSpikeBroker(BrokerClient):
        def __init__(self) -> None:
            self.subscribed: list[int] = []
            self.orders: list[OrderRequest] = []

        def validate_session(self) -> bool:
            return True

        def get_nearest_futures(self, spec) -> FuturesContract:
            raise NotImplementedError

        def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
            q_pe = OptionQuote(
                "SENSEX26DEC81400PE",
                9001,
                "BFO",
                "SENSEX",
                date(2026, 12, 31),
                81400.0,
                OptionType.PE,
                20,
                74.0,
                73.8,
                74.0,
                500_000,
                10_000,
                50_000,
            )
            return OptionChainSnapshot(
                "SENSEX",
                81900.0,
                82000.0,
                date(2026, 12, 31),
                81900.0,
                datetime(2026, 12, 30, 13, 5, 40),
                calls={},
                puts={81400.0: q_pe},
            )

        def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> list[Bar1m]:
            return _make_bars_from_closes([72.0] * 15, start_dt=datetime(2026, 12, 30, 12, 50))

        def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
            return 97.5

        def ensure_ws_subscribed(self, tokens: list[int]) -> None:
            for t in tokens:
                if t not in self.subscribed:
                    self.subscribed.append(t)

        def place_order(self, request: OrderRequest) -> OrderResult:
            self.orders.append(request)
            oid = f"WS-{len(self.orders)}"
            if request.order_type in (OrderType.SL, OrderType.SLM):
                return OrderResult(oid, OrderStatus.OPEN, request.tradingsymbol, request.side, request.order_type, request.quantity, request.trigger_price, datetime.now(), request.tag)
            return OrderResult(oid, OrderStatus.COMPLETE, request.tradingsymbol, request.side, request.order_type, request.quantity, 97.5, datetime.now(), request.tag)

        def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
            return True

        def cancel_order(self, order_id: str) -> bool:
            return True

        def get_order_status(self, order_id: str) -> OrderResult | None:
            return None

        def find_order_by_tag(self, tag: str) -> OrderResult | None:
            return None

        def get_net_positions(self) -> dict[str, int]:
            return {}

        def get_available_margin(self) -> float:
            return 100_000.0

    broker = _WsInstantSpikeBroker()
    cfg = BotConfig(
        mode=BotMode.LIVE,
        use_simulated_feed=False,
        underlyings=["SENSEX"],
        db_path=str(tmp_path / "ws_instant.sqlite"),
        risk=RiskConfig(),
        strategy=StrategyConfig(),
    )
    assert cfg.strategy.spike_window_seconds == 75
    bot = TradingBot(cfg, broker=broker)
    try:
        t_scan = datetime(2026, 12, 30, 13, 5, 40)
        rep = bot.run_cycle(override_now=t_scan)
        assert rep.orders_opened == 0
        assert 9001 in broker.subscribed

        # Intrabar dip to 73.5 @ t+10s, then spike +32.7% to 97.5 @ t+72s (inside 75s window) via WS tick
        bot._on_ws_tick(LiveTick(9001, 73.5, 50_000, 500_000, 73.4, 73.5, t_scan + timedelta(seconds=10)))
        assert not bot._trigger_wake_event.is_set()

        t_hit = t_scan + timedelta(seconds=72)
        bot._on_ws_tick(LiveTick(9001, 97.5, 55_000, 500_000, 97.4, 97.5, t_hit))
        assert bot._trigger_wake_event.is_set()

        opened = bot._process_pending_ws_triggers(override_now=t_hit)
        assert opened == 1
        assert len(bot.open_positions) == 1
        assert bot.open_positions[0].tradingsymbol == "SENSEX26DEC81400PE"
        assert bot.open_positions[0].entry_price == 97.5
    finally:
        bot.close()
