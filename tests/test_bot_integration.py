"""Integration tests for KiteConnectClient (Futures + Weekly Chain + 1m warmup) and TradingBot."""

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

from zerodha_bot.bot import TradingBot
from zerodha_bot.config import BotConfig, DEFAULT_UNDERLYINGS, StrategyConfig, load_config
from zerodha_bot.kite_adapter import KiteConnectClient, SimulatedMarketFeed
from zerodha_bot.models import OrderRequest, OrderType, ProductType, Side


class _FakeKiteSDK:
    """Mock of kiteconnect.KiteConnect verifying Futures, Weekly Chain, 1m historical, and orders."""

    def __init__(self) -> None:
        self.placed_orders: List[Dict[str, Any]] = []
        self.instrument_calls = 0
        self.historical_calls = 0
        self._expiry = date.today()
        self._fut_expiry = date.today() + timedelta(days=20)

    def margins(self) -> Dict[str, Any]:
        return {"equity": {"available": {"live_balance": 150_000.0}}}

    def ltp(self, symbols: List[str]) -> Dict[str, Any]:
        return {sym: {"last_price": 24360.0} for sym in symbols}

    def instruments(self, exchange: str) -> List[Dict[str, Any]]:
        self.instrument_calls += 1
        return [
            {
                "instrument_token": 9001,
                "tradingsymbol": "NIFTY26DECFUT",
                "name": "NIFTY",
                "expiry": self._fut_expiry,
                "strike": 0.0,
                "lot_size": 75,
                "instrument_type": "FUT",
            },
            {
                "instrument_token": 1001,
                "tradingsymbol": "NIFTY26DEC24350CE",
                "name": "NIFTY",
                "expiry": self._expiry,
                "strike": 24350.0,
                "lot_size": 75,
                "instrument_type": "CE",
            },
            {
                "instrument_token": 1002,
                "tradingsymbol": "NIFTY26DEC24350PE",
                "name": "NIFTY",
                "expiry": self._expiry,
                "strike": 24350.0,
                "lot_size": 75,
                "instrument_type": "PE",
            },
        ]

    def quote(self, keys: List[str]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k in keys:
            if "FUT" in k:
                out[k] = {"last_price": 24380.0, "oi": 4_200_000, "volume": 1_200_000}
            else:
                out[k] = {
                    "last_price": 120.0,
                    "oi": 450_000,
                    "volume": 90_000,
                    "depth": {"buy": [{"price": 119.5}], "sell": [{"price": 120.5}]},
                }
        return out

    def historical_data(self, token: int, from_dt: datetime, to_dt: datetime, interval: str, oi: bool = False) -> List[Dict[str, Any]]:
        self.historical_calls += 1
        base = datetime(2026, 12, 1, 9, 15) - timedelta(minutes=210)
        return [
            {
                "date": base + timedelta(minutes=i),
                "open": 100.0 + i * 0.1,
                "high": 101.0 + i * 0.1,
                "low": 99.5 + i * 0.1,
                "close": 100.5 + i * 0.1,
                "volume": 5000,
                "oi": 400000,
            }
            for i in range(210)
        ]

    def place_order(self, **kwargs: Any) -> str:
        self.placed_orders.append(kwargs)
        return "KITE-ORDER-999"

    def order_history(self, order_id: str) -> List[Dict[str, Any]]:
        return [{"order_id": order_id, "status": "COMPLETE", "average_price": 120.25, "quantity": 75}]

    def orders(self) -> List[Dict[str, Any]]:
        return [
            {
                "order_id": "BOT-PARTIAL-1",
                "tradingsymbol": "NIFTY26DEC24350CE",
                "transaction_type": "SELL",
                "status": "COMPLETE",
                "average_price": 150.0,
                "filled_quantity": 65,
                "quantity": 65,
                "tag": "zb_p_abc123",
                "order_timestamp": datetime(2026, 12, 29, 11, 0, 0),
            },
            {
                "order_id": "MANUAL-EXIT-1",
                "tradingsymbol": "NIFTY26DEC24350CE",
                "transaction_type": "SELL",
                "status": "COMPLETE",
                "average_price": 130.0,
                "filled_quantity": 60,
                "quantity": 60,
                "tag": "",
                "order_timestamp": datetime(2026, 12, 29, 12, 10, 0),
            },
            {
                "order_id": "MANUAL-EXIT-2",
                "tradingsymbol": "NIFTY26DEC24350CE",
                "transaction_type": "SELL",
                "status": "COMPLETE",
                "average_price": 135.0,
                "filled_quantity": 120,
                "quantity": 120,
                "tag": "",
                "order_timestamp": datetime(2026, 12, 29, 12, 11, 0),
            },
        ]

    def positions(self) -> Dict[str, Any]:
        return {"net": []}


def test_kite_adapter_resolves_futures_weekly_chain_and_caches_1m_warmup(tmp_path: Path) -> None:
    fake = _FakeKiteSDK()
    client = KiteConnectClient(
        api_key="test",
        access_token="token",
        cache_dir=str(tmp_path / "cache"),
        kite_instance=fake,
        hist_min_interval_sec=0.0,
    )
    spec = DEFAULT_UNDERLYINGS["NIFTY"]
    snap = client.get_weekly_option_chain(spec, strikes_each_side=2)

    assert snap.spot_price == 24360.0
    assert snap.futures is not None
    assert snap.futures.tradingsymbol == "NIFTY26DECFUT"
    assert snap.futures_price == 24380.0
    assert 24350.0 in snap.calls and 24350.0 in snap.puts

    # 1m historical warmup runs once per token
    bars1 = client.get_1m_bars(1001, "NFO", "NIFTY26DEC24350CE")
    bars2 = client.get_1m_bars(1001, "NFO", "NIFTY26DEC24350CE")
    assert len(bars1) >= 200
    assert len(bars2) >= 200
    assert fake.historical_calls == 1
    assert fake.instrument_calls == 1

    res = client.place_order(
        OrderRequest(
            tradingsymbol="NIFTY26DEC24350CE",
            exchange="NFO",
            side=Side.BUY,
            quantity=75,
            product=ProductType.NRML,
            order_type=OrderType.LIMIT,
            price=120.5,
        )
    )
    assert res.order_id == "KITE-ORDER-999"
    assert res.average_price == 120.25
    assert "market_protection" not in fake.placed_orders[-1]

    mkt_res = client.place_order(
        OrderRequest(
            tradingsymbol="NIFTY26DEC24350CE",
            exchange="NFO",
            side=Side.BUY,
            quantity=65,
            product=ProductType.NRML,
            order_type=OrderType.MARKET,
        )
    )
    assert mkt_res.order_id == "KITE-ORDER-999"
    assert fake.placed_orders[-1]["market_protection"] == -1

    # VWAP lookup of manual SELL orders excludes bot partial TP fills (`zb_p_`)
    manual_fill = client.find_latest_exit_fill(
        "NIFTY26DEC24350CE", since=datetime(2026, 12, 29, 10, 0, 0), target_qty=180
    )
    assert manual_fill is not None
    assert manual_fill.quantity == 180
    assert manual_fill.average_price == round((60 * 130.0 + 120 * 135.0) / 180, 4)


def test_end_to_end_simulated_bot_cycle_and_eod_square_off(tmp_path: Path) -> None:
    db_file = tmp_path / "bot.sqlite"
    cfg = BotConfig(
        underlyings=["NIFTY", "SENSEX"],
        respect_market_hours=True,
        db_path=str(db_file),
        strategy=StrategyConfig(
            rsi_bull_max=95.0,
            pcr_bull_min=0.5,
            min_confidence=0.45,
            option_volume_surge_multiplier=1.2,
            futures_volume_surge_multiplier=1.0,
            crossover_lookback_bars=30,
        ),
    )
    feed = SimulatedMarketFeed(
        capital_inr=100_000.0,
        seed=12,
        bias_by_underlying={"NIFTY": 0.0012, "SENSEX": 0.0012},
    )
    bot = TradingBot(cfg, broker=feed)
    try:
        r1 = bot.run_cycle(override_now=datetime(2026, 12, 1, 10, 30))
        assert r1.underlyings_scanned == 2

        # EOD square-off cycle closes any open positions (after 15:39 square_off_time)
        r2 = bot.run_cycle(override_now=datetime(2026, 12, 1, 15, 40))
        assert len(bot.open_positions) == 0
        assert r2.open_positions == 0
    finally:
        bot.close()


def test_load_config_overrides_and_lot_sizes(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        'UNDERLYINGS=NIFTY,SENSEX\nLOT_SIZE_OVERRIDES={"NIFTY": 50}\nVOLUME_SURGE_MULTIPLIER=1.8\n',
        encoding="utf-8",
    )
    cfg = load_config(env_file)
    assert cfg.underlyings == ["NIFTY", "SENSEX"]
    assert cfg.product == ProductType.NRML
    assert cfg.underlying_specs["NIFTY"].lot_size == 50
    assert cfg.strategy.option_volume_surge_multiplier == 1.8
