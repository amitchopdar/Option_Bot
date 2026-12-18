"""Tests for production upgrades: SL limit buffer, fill polling, retries, WebSocket, notifier, backtester."""

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zerodha_bot.backtester import (
    compute_backtest_metrics,
    export_trades_csv,
    run_simulated_backtest,
)
from zerodha_bot.candle_aggregator import Candle1mAggregator
from zerodha_bot.config import BotConfig, DEFAULT_UNDERLYINGS, RiskConfig, StrategyConfig, load_config
from zerodha_bot.execution import ExecutionEngine
from zerodha_bot.kite_adapter import KiteConnectClient
from zerodha_bot.models import (
    BotMode,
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
from zerodha_bot.notifier import Notifier, TelegramNotifier
from zerodha_bot.ws_feed import KiteWebSocketFeed


class _PollFillBroker:
    """Mock broker whose LIMIT entry fills on the 2nd status poll, or never if configured."""

    def __init__(self, fill_on_poll: int = 2) -> None:
        self.fill_on_poll = fill_on_poll
        self.polls = 0
        self.placed: List[OrderRequest] = []
        self.modified: List[Dict[str, Any]] = []
        self.cancelled: List[str] = []

    def place_order(self, request: OrderRequest) -> OrderResult:
        self.placed.append(request)
        if request.order_type in (OrderType.SL, OrderType.SLM):
            return OrderResult(
                order_id="SL-1",
                status=OrderStatus.OPEN,
                tradingsymbol=request.tradingsymbol,
                side=request.side,
                order_type=request.order_type,
                quantity=request.quantity,
                average_price=request.trigger_price,
                timestamp=datetime.now(),
                tag=request.tag,
            )
        return OrderResult(
            order_id="ENT-1",
            status=OrderStatus.OPEN,
            tradingsymbol=request.tradingsymbol,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            average_price=0.0,
            timestamp=datetime.now(),
            tag=request.tag,
        )

    def get_order_status(self, order_id: str) -> OrderResult:
        self.polls += 1
        if self.polls >= self.fill_on_poll:
            return OrderResult(
                order_id=order_id,
                status=OrderStatus.COMPLETE,
                tradingsymbol="NIFTY26DEC24350CE",
                side=Side.BUY,
                order_type=OrderType.LIMIT,
                quantity=75,
                average_price=120.0,
                timestamp=datetime.now(),
            )
        return OrderResult(
            order_id=order_id,
            status=OrderStatus.OPEN,
            tradingsymbol="NIFTY26DEC24350CE",
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            quantity=75,
            average_price=0.0,
            timestamp=datetime.now(),
        )

    def modify_order(self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0) -> bool:
        self.modified.append({"order_id": order_id, "trigger_price": trigger_price, "price": price, "quantity": quantity})
        return True

    def cancel_order(self, order_id: str) -> bool:
        self.cancelled.append(order_id)
        return True

    def find_order_by_tag(self, tag: str) -> None:
        return None


def _sig() -> TradeSignal:
    q = OptionQuote(
        tradingsymbol="NIFTY26DEC24350CE",
        instrument_token=1001,
        exchange="NFO",
        underlying="NIFTY",
        expiry=date(2026, 12, 3),
        strike=24350.0,
        option_type=OptionType.CE,
        lot_size=75,
        ltp=120.0,
        bid=119.5,
        ask=120.5,
        oi=500_000,
        oi_change=20_000,
        volume=60_000,
    )
    return TradeSignal(
        underlying="NIFTY",
        direction=SignalDirection.BULLISH_CE,
        option_type=OptionType.CE,
        contract=q,
        entry_price=120.0,
        stop_loss=96.0,
        target=168.0,
        confidence=0.85,
        reason="Test",
        timestamp=datetime.now(),
    )


def test_entry_fill_polling_and_sl_limit_buffer() -> None:
    cfg = BotConfig(
        mode=BotMode.LIVE,
        use_simulated_feed=False,
        broker_sl_order_type="SL",
        broker_sl_limit_buffer_pct=2.0,
        entry_fill_timeout_seconds=0.5,
        entry_fill_poll_interval_seconds=0.05,
        strategy=StrategyConfig(stop_loss_pct=20.0, max_stop_loss_pts=0.0),
    )
    broker = _PollFillBroker(fill_on_poll=2)
    engine = ExecutionEngine(cfg, broker)  # type: ignore[arg-type]

    pos, orders = engine.open_position(_sig(), quantity=75)
    assert len(orders) == 2
    assert broker.polls >= 2
    sl_req = broker.placed[1]
    assert sl_req.order_type == OrderType.SL
    assert sl_req.trigger_price == 96.0
    assert sl_req.price == 94.1  # 96 * 0.98 = 94.08 rounded to 0.05 tick -> 94.1

    prev_sl = pos.stop_loss
    pos.stop_loss = 110.0
    engine.sync_trailing_sl_with_broker(pos, prev_sl)
    assert broker.modified[0]["trigger_price"] == 110.0
    assert broker.modified[0]["price"] == 107.8


def test_entry_fill_timeout_cancels_unfilled_order() -> None:
    cfg = BotConfig(
        mode=BotMode.LIVE,
        use_simulated_feed=False,
        entry_fill_timeout_seconds=0.15,
        entry_fill_poll_interval_seconds=0.05,
    )
    broker = _PollFillBroker(fill_on_poll=99)
    engine = ExecutionEngine(cfg, broker)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="did not fill"):
        engine.open_position(_sig(), quantity=75)
    assert broker.cancelled == ["ENT-1"]


def test_kite_retry_read_recovers_transient_and_fails_fast_on_token_error(tmp_path: Path) -> None:
    class TokenException(Exception):
        pass

    class _FlakySDK:
        def __init__(self) -> None:
            self.margin_calls = 0

        def margins(self) -> Dict[str, Any]:
            self.margin_calls += 1
            if self.margin_calls < 3:
                raise ConnectionError("Temporary 502")
            return {"equity": {"available": {"live_balance": 99_000.0}}}

        def ltp(self, syms: List[str]) -> Dict[str, Any]:
            raise TokenException("Expired token")

    sdk = _FlakySDK()
    client = KiteConnectClient(
        api_key="k",
        access_token="t",
        cache_dir=str(tmp_path / "c"),
        kite_instance=sdk,
        retry_attempts=3,
        retry_base_delay_sec=0.01,
    )
    assert client.get_available_margin() == 99_000.0
    assert sdk.margin_calls == 3

    with pytest.raises(TokenException):
        client.get_quote_ltp("NFO", "NIFTY26DEC24350CE")


def test_websocket_feed_updates_aggregator_and_fresh_tick_cache() -> None:
    class _FakeTicker:
        MODE_FULL = "full"

        def __init__(self) -> None:
            self.subscribed: List[int] = []
            self.on_ticks = None
            self.on_connect = None
            self.on_close = None
            self.on_error = None

        def connect(self, threaded: bool = True) -> None:
            if self.on_connect:
                self.on_connect(self, {})

        def subscribe(self, tokens: List[int]) -> None:
            self.subscribed.extend(tokens)

        def set_mode(self, mode: str, tokens: List[int]) -> None:
            pass

        def close(self) -> None:
            pass

    agg = Candle1mAggregator()
    ticker = _FakeTicker()
    ws = KiteWebSocketFeed("k", "t", agg, ticker_instance=ticker)
    ws.start()
    ws.ensure_subscribed([1001])
    assert 1001 in ticker.subscribed

    ticker.on_ticks(
        ticker,
        [
            {
                "instrument_token": 1001,
                "last_price": 125.5,
                "volume_traded": 5000,
                "oi": 300000,
                "depth": {"buy": [{"price": 125.0}], "sell": [{"price": 126.0}]},
                "exchange_timestamp": datetime(2026, 12, 1, 10, 1, 10),
            },
            {
                "instrument_token": 1001,
                "last_price": 127.0,
                "volume_traded": 5500,
                "oi": 300500,
                "depth": {"buy": [{"price": 126.5}], "sell": [{"price": 127.5}]},
                "exchange_timestamp": datetime(2026, 12, 1, 10, 2, 5),
            },
        ],
    )
    tick = ws.get_fresh_tick(1001)
    assert tick is not None and tick.ltp == 127.0
    assert len(agg.get_closed_bars(1001)) == 1
    ws.stop()


def test_telegram_notifier_disabled_safe_and_simulated_backtest(tmp_path: Path) -> None:
    tn = TelegramNotifier("", "")
    assert tn.enabled is False
    assert tn.send("Title", "Msg") is False

    cfg = BotConfig(
        risk=RiskConfig(lots_per_trade=3),
    )
    report = run_simulated_backtest(cfg, underlying="NIFTY", days=5, seed=42)
    assert report.days == 5
    assert report.source == "simulated"
    out_csv = tmp_path / "bt_trades.csv"
    export_trades_csv(report, out_csv)
    assert out_csv.exists()
