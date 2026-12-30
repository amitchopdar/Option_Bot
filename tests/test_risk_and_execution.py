"""Tests for risk manager, freeze slicing, live broker SL lifecycle, and reconciliation."""

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from zerodha_bot.config import BotConfig, DEFAULT_UNDERLYINGS, RiskConfig, StrategyConfig, load_config
from zerodha_bot.execution import ExecutionEngine, estimate_zerodha_option_charges
from zerodha_bot.kite_adapter import BrokerClient, SimulatedMarketFeed
from zerodha_bot.models import (
    Bar1m,
    BotMode,
    FuturesContract,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderType,
    Side,
    SignalDirection,
    TradeSignal,
)
from zerodha_bot.risk import RiskManager, split_freeze_slices


class _MockLiveBroker(BrokerClient):
    """In-memory mock broker verifying marketable LIMIT, resting SL-M, modify, cancel, and reconcile."""

    def __init__(self) -> None:
        self.orders: List[OrderRequest] = []
        self.modified: List[tuple[str, float]] = []
        self.cancelled: List[str] = []
        self.net_positions: Dict[str, int] = {}
        self.sl_status_override: Optional[OrderStatus] = None
        self._seq = 0

    def validate_session(self) -> bool:
        return True

    def get_nearest_futures(self, spec) -> FuturesContract:
        raise NotImplementedError

    def get_weekly_option_chain(self, spec, strikes_each_side: int = 8) -> OptionChainSnapshot:
        raise NotImplementedError

    def get_1m_bars(self, instrument_token: int, exchange: str, tradingsymbol: str, lookback_bars: int = 240) -> List[Bar1m]:
        return []

    def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
        return 140.0

    def place_order(self, request: OrderRequest) -> OrderResult:
        self._seq += 1
        oid = f"LIVE-{self._seq}"
        self.orders.append(request)
        if request.order_type in (OrderType.SL, OrderType.SLM):
            return OrderResult(
                order_id=oid,
                status=OrderStatus.OPEN,
                tradingsymbol=request.tradingsymbol,
                side=request.side,
                order_type=request.order_type,
                quantity=request.quantity,
                average_price=request.trigger_price,
                timestamp=datetime.now(),
                tag=request.tag,
            )
        delta = request.quantity if request.side == Side.BUY else -request.quantity
        self.net_positions[request.tradingsymbol] = self.net_positions.get(request.tradingsymbol, 0) + delta
        return OrderResult(
            order_id=oid,
            status=OrderStatus.COMPLETE,
            tradingsymbol=request.tradingsymbol,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            average_price=120.0 if request.side == Side.BUY else 168.0,
            timestamp=datetime.now(),
            tag=request.tag,
        )

    def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
        self.modified.append((order_id, trigger_price))
        return True

    def cancel_order(self, order_id: str) -> bool:
        self.cancelled.append(order_id)
        return True

    def get_order_status(self, order_id: str) -> Optional[OrderResult]:
        if self.sl_status_override == OrderStatus.COMPLETE:
            return OrderResult(
                order_id=order_id,
                status=OrderStatus.COMPLETE,
                tradingsymbol="NIFTY26DEC24350CE",
                side=Side.SELL,
                order_type=OrderType.SLM,
                quantity=75,
                average_price=96.0,
                timestamp=datetime.now(),
            )
        return OrderResult(
            order_id=order_id,
            status=OrderStatus.OPEN,
            tradingsymbol="NIFTY26DEC24350CE",
            side=Side.SELL,
            order_type=OrderType.SLM,
            quantity=75,
            average_price=96.0,
            timestamp=datetime.now(),
        )

    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        return None

    def get_net_positions(self) -> Dict[str, int]:
        return dict(self.net_positions)

    def get_available_margin(self) -> float:
        return 150_000.0


def _sample_signal(underlying: str = "NIFTY", entry_price: float = 120.0) -> TradeSignal:
    spec = DEFAULT_UNDERLYINGS[underlying]
    q = OptionQuote(
        tradingsymbol=f"{underlying}26DEC24350CE",
        instrument_token=111,
        exchange=spec.fo_exchange,
        underlying=underlying,
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        lot_size=spec.lot_size,
        ltp=entry_price,
        bid=entry_price - 0.5,
        ask=entry_price + 0.5,
        oi=500_000,
        oi_change=50_000,
        volume=60_000,
    )
    return TradeSignal(
        underlying=underlying,
        direction=SignalDirection.BULLISH_CE,
        option_type=OptionType.CE,
        contract=q,
        entry_price=entry_price,
        stop_loss=round(entry_price * 0.8, 2),
        target=round(entry_price * 1.4, 2),
        confidence=0.85,
        reason="Test signal",
        timestamp=datetime.now(),
    )


def test_risk_sizing_freeze_slices_cooldown_and_kill_switch() -> None:
    assert split_freeze_slices(3750, lot_size=75, freeze_qty=1800) == [1800, 1800, 150]

    risk = RiskManager(
        RiskConfig(
            lots_per_trade=3,
            lots_by_underlying={"NIFTY": 3},
            max_daily_loss_inr=3_000.0,
            max_open_positions=1,
            max_trades_per_day=4,
            cooldown_after_sl_seconds=300,
        )
    )
    now = datetime(2026, 12, 1, 10, 0)
    sig = _sample_signal("NIFTY", entry_price=100.0)
    spec = DEFAULT_UNDERLYINGS["NIFTY"]

    dec = risk.evaluate_entry(sig, spec, [], available_margin=100_000.0, now=now)
    assert dec.allowed is True
    assert dec.quantity == 195  # 3 lots * 65

    # Insufficient margin rejects fixed-lot entry cleanly
    dec_low = risk.evaluate_entry(sig, spec, [], available_margin=5_000.0, now=now)
    assert dec_low.allowed is False
    assert "margin" in dec_low.reason.lower()

    risk.record_exit(120.0, "BREAKEVEN_SL", now)
    dec_be = risk.evaluate_entry(sig, spec, [], available_margin=100_000.0, now=now + timedelta(seconds=10))
    assert dec_be.allowed is True  # No 5-min cooldown on breakeven/profitable exit!

    risk.record_exit(-1500.0, "STOP_LOSS", now)
    dec_cool = risk.evaluate_entry(sig, spec, [], available_margin=100_000.0, now=now + timedelta(seconds=60))
    assert dec_cool.allowed is False
    assert "cooldown" in dec_cool.reason.lower()

    risk.record_exit(-1800.0, "STOP_LOSS", now + timedelta(minutes=10))
    dec_ks = risk.evaluate_entry(sig, spec, [], available_margin=100_000.0, now=now + timedelta(minutes=20))
    assert dec_ks.allowed is False
    assert "kill-switch" in dec_ks.reason.lower()


def test_paper_execution_charges_and_pnl() -> None:
    cfg = BotConfig()
    feed = SimulatedMarketFeed()
    engine = ExecutionEngine(cfg, feed, paper_slippage_bps=0.0)
    sig = _sample_signal("SENSEX", entry_price=200.0)

    pos, orders = engine.open_position(sig, quantity=20)
    assert len(orders) == 1
    assert orders[0].average_price == 200.0
    assert engine.get_available_margin() == 10_000_000.0 - (200.0 * 20)

    exit_ord = engine.close_position(pos, exit_price_hint=260.0, exit_reason="TARGET_HIT")
    assert exit_ord.average_price == 260.0
    expected_charges = estimate_zerodha_option_charges(200.0, 260.0, 20)
    assert pos.realized_pnl == round((260.0 - 200.0) * 20 - expected_charges, 2)


def test_live_execution_marketable_limit_resting_sl_and_reconcile() -> None:
    cfg = BotConfig(
        mode=BotMode.LIVE,
        use_simulated_feed=False,
        use_marketable_limit=True,
        limit_slippage_buffer_pct=0.5,
        enable_broker_sl_order=True,
        strategy=StrategyConfig(stop_loss_pct=20.0, max_stop_loss_pts=0.0),
    )
    broker = _MockLiveBroker()
    engine = ExecutionEngine(cfg, broker)
    sig = _sample_signal("NIFTY", entry_price=120.0)

    pos, orders = engine.open_position(sig, quantity=75)
    assert len(orders) == 2
    assert broker.orders[0].order_type == OrderType.LIMIT
    assert broker.orders[0].product.value == "NRML"
    assert broker.orders[0].price == 120.6  # 120 * 1.005 rounded to 0.05
    assert broker.orders[1].order_type == OrderType.SL
    assert broker.orders[1].product.value == "NRML"
    assert broker.orders[1].trigger_price == 96.0
    assert broker.orders[1].price == 94.1
    assert pos.broker_sl_order_id == "LIVE-2"

    # Trailing SL updates broker SL order
    prev_sl = pos.stop_loss
    pos.stop_loss = 135.0
    engine.sync_trailing_sl_with_broker(pos, prev_sl)
    assert broker.modified == [("LIVE-2", 135.0)]

    # Target exit cancels resting broker SL BEFORE placing exit SELL
    engine.close_position(pos, exit_price_hint=168.0, exit_reason="TARGET_HIT")
    assert broker.cancelled == ["LIVE-2"]
    assert broker.orders[-1].side == Side.SELL
    assert broker.orders[-1].order_type == OrderType.MARKET
    assert pos.is_open is False

    # Reconcile manual exit in Kite
    pos2, _ = engine.open_position(sig, quantity=75)
    broker.net_positions["NIFTY26DEC24350CE"] = 0
    closed = engine.reconcile_live_positions([pos2])
    assert len(closed) == 1
    assert closed[0].exit_reason == "MANUAL_OR_BROKER_EXIT"


def test_partial_close_position_updates_qty_and_pnl_and_broker_sl() -> None:
    cfg = BotConfig(mode=BotMode.LIVE, use_simulated_feed=False, enable_broker_sl_order=True)
    broker = _MockLiveBroker()
    engine = ExecutionEngine(cfg, broker)
    sig = _sample_signal("NIFTY", entry_price=120.0)

    pos, _ = engine.open_position(sig, quantity=225)  # 3 lots
    pos.stop_loss = 120.0  # moved to breakeven by strategy
    ord_part, net_part = engine.partial_close_position(pos, 150, 156.0, "PARTIAL_PROFIT_30")
    assert ord_part.quantity == 150
    assert pos.quantity == 75
    assert pos.partial_realized_pnl == net_part
    assert broker.modified[-1] == ("LIVE-2", 120.0)

    engine.close_position(pos, 168.0, "TRAILING_SL")
    assert pos.is_open is False
    assert pos.realized_pnl > net_part


def test_default_config_lot_size_trade_cap_and_market_entry() -> None:
    cfg = load_config()
    assert cfg.underlying_specs["NIFTY"].lot_size == 65
    assert cfg.risk.max_trades_per_day == 60
    assert cfg.use_marketable_limit is False

    live_cfg = BotConfig(mode=BotMode.LIVE, use_simulated_feed=False, enable_broker_sl_order=False)
    broker = _MockLiveBroker()
    engine = ExecutionEngine(live_cfg, broker)
    sig = _sample_signal("NIFTY", entry_price=120.0)

    pos, orders = engine.open_position(sig, quantity=65)
    assert len(orders) == 1
    assert broker.orders[0].order_type == OrderType.MARKET
    assert broker.orders[0].price == 0.0
    assert pos.quantity == 65


def test_partial_close_resizes_sl_before_sell_and_ignores_rejected_tp_or_exit() -> None:
    class _OrderTraceBroker(_MockLiveBroker):
        def __init__(self) -> None:
            super().__init__()
            self.events: List[tuple[str, str, int]] = []
            self.reject_next_market_sell = False

        def place_order(self, request: OrderRequest) -> OrderResult:
            self._seq += 1
            oid = f"TRACE-{self._seq}"
            self.orders.append(request)
            if request.order_type in (OrderType.SL, OrderType.SLM):
                self.events.append(("SL_PLACE", oid, request.quantity))
                return OrderResult(
                    order_id=oid,
                    status=OrderStatus.OPEN,
                    tradingsymbol=request.tradingsymbol,
                    side=request.side,
                    order_type=request.order_type,
                    quantity=request.quantity,
                    average_price=request.trigger_price,
                    timestamp=datetime.now(),
                    tag=request.tag,
                )
            if request.side == Side.SELL and self.reject_next_market_sell:
                self.events.append(("SELL_REJECTED", oid, request.quantity))
                return OrderResult(
                    order_id=oid,
                    status=OrderStatus.REJECTED,
                    tradingsymbol=request.tradingsymbol,
                    side=request.side,
                    order_type=request.order_type,
                    quantity=request.quantity,
                    average_price=104.65,
                    timestamp=datetime.now(),
                    tag=request.tag,
                    message="Insufficient funds. Check orderbook for open orders.",
                )
            self.events.append(("SELL_OK" if request.side == Side.SELL else "BUY_OK", oid, request.quantity))
            delta = request.quantity if request.side == Side.BUY else -request.quantity
            self.net_positions[request.tradingsymbol] = self.net_positions.get(request.tradingsymbol, 0) + delta
            return OrderResult(
                order_id=oid,
                status=OrderStatus.COMPLETE,
                tradingsymbol=request.tradingsymbol,
                side=request.side,
                order_type=request.order_type,
                quantity=request.quantity,
                average_price=52.95 if request.side == Side.BUY else 105.0,
                timestamp=datetime.now(),
                tag=request.tag,
            )

        def modify_order(
            self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0
        ) -> bool:
            self.events.append(("SL_MODIFY", order_id, quantity))
            return super().modify_order(order_id, trigger_price=trigger_price, price=price, quantity=quantity)

    cfg = BotConfig(mode=BotMode.LIVE, use_simulated_feed=False, enable_broker_sl_order=True)
    broker = _OrderTraceBroker()
    engine = ExecutionEngine(cfg, broker)
    sig = _sample_signal("SENSEX", entry_price=52.95)
    pos, _ = engine.open_position(sig, quantity=120)
    assert pos.broker_sl_order_id == "TRACE-2"

    # 1. Rejected partial SELL must NOT book PnL or shrink position qty, and must restore SL back to 120
    broker.events.clear()
    broker.reject_next_market_sell = True
    rej_ord, net_rej = engine.partial_close_position(pos, 60, 104.65, "TP1_PARTIAL_BOOK")
    assert rej_ord.status == OrderStatus.REJECTED
    assert net_rej == 0.0
    assert pos.quantity == 120
    assert pos.partial_realized_pnl == 0.0
    assert pos.charges == 0.0
    assert broker.events == [
        ("SL_MODIFY", "TRACE-2", 60),
        ("SELL_REJECTED", "TRACE-3", 60),
        ("SL_MODIFY", "TRACE-2", 120),
    ]

    # 2. Successful partial SELL modifies resting SL from 120 -> 60 BEFORE placing the SELL order
    broker.events.clear()
    broker.reject_next_market_sell = False
    ok_ord, net_ok = engine.partial_close_position(pos, 60, 105.0, "TP1_PARTIAL_BOOK")
    assert ok_ord.status == OrderStatus.COMPLETE
    assert net_ok > 0.0
    assert pos.quantity == 60
    assert broker.events == [
        ("SL_MODIFY", "TRACE-2", 60),
        ("SELL_OK", "TRACE-4", 60),
    ]

    # 3. Rejected full exit must keep position open and restore resting broker SL for remaining 60 qty
    broker.events.clear()
    broker.reject_next_market_sell = True
    rej_exit = engine.close_position(pos, 105.0, "TRAILING_SL")
    assert rej_exit.status == OrderStatus.REJECTED
    assert pos.is_open is True
    assert pos.quantity == 60
    assert pos.broker_sl_order_id == "TRACE-6"
    assert broker.events[-1] == ("SL_PLACE", "TRACE-6", 60)


def test_rolling_realized_peak_kill_switch_and_sqlite_persistence(tmp_path) -> None:
    from zerodha_bot.bot import TradingBot
    from zerodha_bot.models import Position
    from zerodha_bot.notifier import Notifier
    from zerodha_bot.storage import BotStorage
    from zerodha_bot.volumetric_order_blocks import IST

    class _CapNotifier(Notifier):
        def __init__(self) -> None:
            self.messages: List[tuple[str, str]] = []

        def send(self, title: str, message: str) -> bool:
            self.messages.append((title, message))
            return True

    now = datetime(2026, 12, 30, 10, 0)
    risk = RiskManager(
        RiskConfig(
            lots_per_trade=4,
            max_daily_loss_inr=5_000.0,
            max_open_positions=3,
            max_trades_per_day=60,
            cooldown_after_sl_seconds=300,
        )
    )
    assert risk.peak_realized_pnl_today == 0.0
    assert risk.kill_switch_floor_inr == -5_000.0

    # Trade 1 books +8,000 -> rolling peak = 8,000, kill-switch floor trails to +3,000
    risk.record_exit(8_000.0, "TRAILING_SL", now)
    assert risk.peak_realized_pnl_today == 8_000.0
    assert risk.kill_switch_floor_inr == 3_000.0

    # Trade 2 books -2,000 -> realized drops to 6,000, peak stays 8,000, floor stays +3,000
    risk.record_exit(-2_000.0, "STOP_LOSS", now + timedelta(minutes=10))
    assert risk.peak_realized_pnl_today == 8_000.0
    assert risk.kill_switch_floor_inr == 3_000.0

    # Open Trade 3: normal -2,000 MTM pullback (total = +4,000 > +3,000) does NOT trigger
    open_pos = Position(
        position_id="POS-OPEN-3",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC25500CE",
        exchange="NFO",
        expiry=date(2026, 12, 31),
        strike=25500.0,
        option_type=OptionType.CE,
        quantity=260,
        lot_size=65,
        entry_price=50.0,
        current_price=42.31,  # unrealized ~= -1,999.4 -> total > 3,000
        stop_loss=35.0,
        target=100.0,
        highest_price=70.0,  # Note: open MTM high must NOT raise realized peak!
        trailing_active=False,
        opened_at=now + timedelta(minutes=20),
        entry_order_id="ENT-3",
    )
    assert risk.peak_realized_pnl_today == 8_000.0
    assert risk.is_kill_switch_triggered([open_pos]) is False

    # Trade 3 drops to -3,100 unrealized (total = 6,000 - 3,100 = +2,900 <= +3,000) -> TRIGGERED!
    open_pos.current_price = 38.0  # -12 * 260 = -3,120 -> total = 2,880 <= 3,000
    assert risk.is_kill_switch_triggered([open_pos]) is True
    dec = risk.evaluate_entry(_sample_signal("BANKNIFTY", 50.0), DEFAULT_UNDERLYINGS["BANKNIFTY"], [open_pos], 100_000.0, now + timedelta(minutes=21))
    assert dec.allowed is False
    assert "rolling kill-switch" in dec.reason.lower()

    # Next trading day resets peak back to 0.0 (floor = -5,000)
    risk.reset_if_new_day(datetime(2026, 12, 31, 9, 15))
    assert risk.peak_realized_pnl_today == 0.0
    assert risk.kill_switch_floor_inr == -5_000.0

    # Persistence check across BotStorage + TradingBot restart (including partial_realized_pnl without double-count)
    db_path = tmp_path / "rolling_ks.sqlite"
    store = BotStorage(str(db_path))
    try:
        t_open = datetime.now(IST).replace(tzinfo=None, hour=9, minute=20, second=0, microsecond=0)
        closed_win = Position(
            position_id="POS-W1",
            underlying="SENSEX",
            tradingsymbol="SENSEX26DEC83400CE",
            exchange="BFO",
            expiry=t_open.date(),
            strike=83400.0,
            option_type=OptionType.CE,
            quantity=120,
            lot_size=20,
            entry_price=50.0,
            current_price=116.67,
            stop_loss=90.0,
            target=100.0,
            highest_price=120.0,
            trailing_active=True,
            opened_at=t_open,
            entry_order_id="E-W1",
            closed_at=t_open + timedelta(minutes=5),
            exit_price=116.67,
            exit_reason="TRAILING_SL",
            realized_pnl=8_000.0,
        )
        closed_loss = Position(
            position_id="POS-L1",
            underlying="NIFTY",
            tradingsymbol="NIFTY26DEC25500CE",
            exchange="NFO",
            expiry=t_open.date(),
            strike=25500.0,
            option_type=OptionType.CE,
            quantity=260,
            lot_size=65,
            entry_price=50.0,
            current_price=42.31,
            stop_loss=42.31,
            target=100.0,
            highest_price=55.0,
            trailing_active=False,
            opened_at=t_open + timedelta(minutes=10),
            entry_order_id="E-L1",
            closed_at=t_open + timedelta(minutes=12),
            exit_price=42.31,
            exit_reason="STOP_LOSS",
            realized_pnl=-2_000.0,
        )
        # Open position that already booked +1,500 partial TP1 (realized now = 6,000 + 1,500 = 7,500; peak still 8,000!)
        open_runner = Position(
            position_id="POS-R1",
            underlying="BANKNIFTY",
            tradingsymbol="BANKNIFTY26DEC63000CE",
            exchange="NFO",
            expiry=t_open.date(),
            strike=63000.0,
            option_type=OptionType.CE,
            quantity=90,
            lot_size=30,
            initial_quantity=180,
            partial_profit_booked=True,
            partial_realized_pnl=1_500.0,
            entry_price=50.0,
            current_price=50.0,
            stop_loss=50.0,
            target=100.0,
            highest_price=100.0,
            trailing_active=True,
            opened_at=t_open + timedelta(minutes=15),
            entry_order_id="E-R1",
        )
        store.upsert_position(closed_win, "live")
        store.upsert_position(closed_loss, "live")
        store.upsert_position(open_runner, "live")
        store.upsert_daily_peak_pnl(t_open.date(), "live", 8_000.0)
    finally:
        store.close()

    cap_notifier = _CapNotifier()
    bot = TradingBot(
        BotConfig(
            mode=BotMode.LIVE,
            use_simulated_feed=False,
            underlyings=["BANKNIFTY"],
            db_path=str(db_path),
            risk=RiskConfig(max_daily_loss_inr=5_000.0),
            strategy=StrategyConfig(),
        ),
        broker=_MockLiveBroker(),
        notifier=cap_notifier,
    )
    try:
        assert bot._risk.peak_realized_pnl_today == 8_000.0
        assert bot._risk.kill_switch_floor_inr == 3_000.0
        assert bot._risk.realized_pnl_today(bot.open_positions) == 7_500.0
        assert bot._risk.total_daily_pnl(bot.open_positions) == 7_500.0
        assert "Realized Peak: INR 8000.00 | Rolling Kill-Switch: INR 3000.00" in bot._format_status()

        # When open runner drops to -5,000 unrealized -> total = +2,500 <= +3,000 floor -> sends alert ONCE per day
        bot.open_positions[0].current_price = 50.0 - (5_000.0 / 90.0)
        bot._maybe_send_kill_switch_alert(t_open + timedelta(minutes=20))
        bot._maybe_send_kill_switch_alert(t_open + timedelta(minutes=21))
        ks_msgs = [(t, m) for t, m in cap_notifier.messages if t == "DAILY KILL-SWITCH TRIGGERED"]
        assert len(ks_msgs) == 1
        assert "Realized Peak: INR 8000.00 | Floor: INR 3000.00" in ks_msgs[0][1]
    finally:
        bot.close()
