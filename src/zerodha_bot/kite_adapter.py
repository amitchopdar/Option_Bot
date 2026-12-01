"""Zerodha Kite Connect v3 client and simulated futures/option-chain market feed."""

from __future__ import annotations

import json
import math
import random
import time as time_mod
import uuid
from abc import ABC, abstractmethod
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .candle_aggregator import Candle1mAggregator
from .config import UnderlyingSpec
from .ws_feed import KiteWebSocketFeed
from .models import (
    Bar1m,
    FuturesContract,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderType,
    Side,
)


def round_to_strike(price: float, step: float) -> float:
    if step <= 0:
        return price
    return round(price / step) * step


def round_to_tick(price: float, tick: float = 0.05) -> float:
    if tick <= 0:
        return round(price, 2)
    return round(round(price / tick) * tick, 2)


def next_weekly_expiry(ref_date: date, weekday: int) -> date:
    days_ahead = (weekday - ref_date.weekday()) % 7
    return ref_date + timedelta(days=days_ahead)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_option_price(
    spot: float,
    strike: float,
    years_to_expiry: float,
    iv: float,
    option_type: OptionType,
    rate: float = 0.065,
) -> Tuple[float, float]:
    """Compute theoretical European option price and approximate delta."""
    t = max(years_to_expiry, 1.0 / (365.0 * 24.0))
    sigma = max(iv, 0.05)
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-rate * t)
    if option_type == OptionType.CE:
        price = spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
        delta = _norm_cdf(d1)
    else:
        price = strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
    return max(0.5, round(price, 2)), round(delta, 4)


class BrokerClient(ABC):
    """Abstract market data and order execution interface."""

    @abstractmethod
    def validate_session(self) -> bool:
        """Validate broker session / token before trading."""

    @abstractmethod
    def get_nearest_futures(self, spec: UnderlyingSpec) -> FuturesContract:
        """Fetch nearest active futures contract quote."""

    @abstractmethod
    def get_weekly_option_chain(
        self, spec: UnderlyingSpec, strikes_each_side: int = 8
    ) -> OptionChainSnapshot:
        """Fetch nearest weekly expiry option chain around ATM (with futures snapshot)."""

    @abstractmethod
    def get_1m_bars(
        self,
        instrument_token: int,
        exchange: str,
        tradingsymbol: str,
        lookback_bars: int = 240,
    ) -> List[Bar1m]:
        """Return closed 1-minute OHLCV bars (warmed up >= 200 bars when available)."""

    @abstractmethod
    def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
        """Fetch latest traded price for an option contract."""

    @abstractmethod
    def place_order(self, request: OrderRequest) -> OrderResult:
        """Submit a new order."""

    @abstractmethod
    def modify_order(
        self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0
    ) -> bool:
        """Modify an open order's price / trigger price / quantity."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """Cancel an open order."""

    @abstractmethod
    def get_order_status(self, order_id: str) -> Optional[OrderResult]:
        """Fetch latest status and average fill price of an order."""

    @abstractmethod
    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        """Lookup a recently placed order by tag for idempotency."""

    @abstractmethod
    def get_net_positions(self) -> Dict[str, int]:
        """Return map of tradingsymbol -> net open quantity from broker."""

    @abstractmethod
    def get_available_margin(self) -> float:
        """Return available cash/margin in INR."""

    def close(self) -> None:
        """Release any background connections (e.g., WebSocket)."""
        return None


class KiteConnectClient(BrokerClient):
    """Live Zerodha Kite Connect v3 adapter with retries and optional KiteTicker WebSocket."""

    _NON_RETRYABLE_NAMES = {
        "TokenException",
        "PermissionException",
        "InputException",
        "OrderException",
    }

    def __init__(
        self,
        api_key: str,
        access_token: str,
        cache_dir: str = "data/cache",
        kite_instance: Optional[Any] = None,
        hist_min_interval_sec: float = 0.35,
        enable_websocket: bool = False,
        ws_feed: Optional[KiteWebSocketFeed] = None,
        retry_attempts: int = 3,
        retry_base_delay_sec: float = 0.3,
    ) -> None:
        if kite_instance is not None:
            self._kite = kite_instance
        else:
            try:
                from kiteconnect import KiteConnect  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "kiteconnect package is not installed. Run: pip install kiteconnect"
                ) from exc
            if not api_key or not access_token:
                raise ValueError(
                    "KITE_API_KEY and KITE_ACCESS_TOKEN must be set for live KiteConnectClient."
                )
            self._kite = KiteConnect(api_key=api_key)
            self._kite.set_access_token(access_token)

        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._instruments_by_exchange: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._baseline_oi: Dict[str, int] = {}
        self._baseline_oi_date: date = date.today()
        self._aggregator = Candle1mAggregator(max_bars=320)
        self._hist_min_interval = hist_min_interval_sec
        self._last_hist_call_ts = 0.0
        self._retry_attempts = max(1, retry_attempts)
        self._retry_base_delay = retry_base_delay_sec
        self._symbol_token_map: Dict[str, int] = {}

        self._ws: Optional[KiteWebSocketFeed] = ws_feed
        if self._ws is None and enable_websocket and api_key and access_token:
            self._ws = KiteWebSocketFeed(api_key, access_token, self._aggregator)
            self._ws.start()

    def close(self) -> None:
        if self._ws is not None:
            self._ws.stop()

    def _retry_read(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        last_exc: Optional[Exception] = None
        for attempt in range(self._retry_attempts):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                last_exc = exc
                if exc.__class__.__name__ in self._NON_RETRYABLE_NAMES:
                    raise
                if attempt < self._retry_attempts - 1:
                    time_mod.sleep(self._retry_base_delay * (2**attempt))
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def generate_login_url(api_key: str) -> str:
        try:
            from kiteconnect import KiteConnect  # type: ignore
        except ImportError as exc:
            raise RuntimeError("kiteconnect package is not installed.") from exc
        return str(KiteConnect(api_key=api_key).login_url())

    @staticmethod
    def exchange_request_token(api_key: str, api_secret: str, request_token: str) -> str:
        try:
            from kiteconnect import KiteConnect  # type: ignore
        except ImportError as exc:
            raise RuntimeError("kiteconnect package is not installed.") from exc
        kite = KiteConnect(api_key=api_key)
        data = kite.generate_session(request_token, api_secret=api_secret)
        return str(data["access_token"])

    def validate_session(self) -> bool:
        try:
            self.get_available_margin()
            return True
        except Exception as exc:
            raise RuntimeError(
                f"Zerodha Kite session invalid or expired. Regenerate KITE_ACCESS_TOKEN: {exc}"
            ) from exc

    def _load_instruments(self, exchange: str) -> List[Dict[str, Any]]:
        today = date.today()
        if today != self._baseline_oi_date:
            self._baseline_oi.clear()
            self._baseline_oi_date = today

        today_str = today.isoformat()
        cache_key = (exchange, today_str)
        if cache_key in self._instruments_by_exchange:
            return self._instruments_by_exchange[cache_key]

        cache_file = self._cache_dir / f"instruments_{exchange}_{today_str}.json"
        if cache_file.exists():
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            self._instruments_by_exchange[cache_key] = raw
            return raw

        instruments = self._retry_read(self._kite.instruments, exchange)
        serializable: List[Dict[str, Any]] = []
        for row in instruments:
            item = dict(row)
            if isinstance(item.get("expiry"), date):
                item["expiry"] = item["expiry"].isoformat()
            serializable.append(item)
        cache_file.write_text(json.dumps(serializable), encoding="utf-8")
        self._instruments_by_exchange[cache_key] = serializable
        return serializable

    @staticmethod
    def _parse_expiry(raw_expiry: Any) -> Optional[date]:
        if isinstance(raw_expiry, datetime):
            return raw_expiry.date()
        if isinstance(raw_expiry, date):
            return raw_expiry
        if isinstance(raw_expiry, str) and raw_expiry:
            return date.fromisoformat(raw_expiry[:10])
        return None

    def _find_nearest_futures_row(self, spec: UnderlyingSpec) -> Dict[str, Any]:
        today = date.today()
        instruments = self._load_instruments(spec.fo_exchange)
        futs: List[Tuple[date, Dict[str, Any]]] = []
        for row in instruments:
            if row.get("name") == spec.fo_name and row.get("instrument_type") == "FUT":
                exp = self._parse_expiry(row.get("expiry"))
                if exp is not None and exp >= today:
                    futs.append((exp, row))
        if not futs:
            raise RuntimeError(f"No active FUT instruments found for {spec.symbol} on {spec.fo_exchange}")
        futs.sort(key=lambda x: x[0])
        return futs[0][1]

    def get_nearest_futures(self, spec: UnderlyingSpec) -> FuturesContract:
        row = self._find_nearest_futures_row(spec)
        tsym = str(row["tradingsymbol"])
        qkey = f"{spec.fo_exchange}:{tsym}"
        q = self._kite.quote([qkey])[qkey]
        exp = self._parse_expiry(row.get("expiry")) or date.today()
        tok = int(row["instrument_token"])
        ltp = float(q.get("last_price") or 0.0)
        vol = int(q.get("volume") or 0)
        oi = int(q.get("oi") or 0)
        self._aggregator.on_quote(tok, ltp, vol, oi, datetime.now())
        return FuturesContract(
            tradingsymbol=tsym,
            instrument_token=tok,
            exchange=spec.fo_exchange,
            underlying=spec.symbol,
            expiry=exp,
            lot_size=int(row.get("lot_size") or spec.lot_size),
            ltp=ltp,
            day_volume=vol,
            oi=oi,
        )

    def get_weekly_option_chain(
        self, spec: UnderlyingSpec, strikes_each_side: int = 8
    ) -> OptionChainSnapshot:
        spot_resp = self._retry_read(self._kite.ltp, [spec.spot_symbol])
        spot = float(spot_resp[spec.spot_symbol]["last_price"])
        atm = round_to_strike(spot, spec.strike_step)
        today = date.today()

        instruments = self._load_instruments(spec.fo_exchange)
        fut_row = self._find_nearest_futures_row(spec)
        fut_tsym = str(fut_row["tradingsymbol"])
        fut_qkey = f"{spec.fo_exchange}:{fut_tsym}"

        options: List[Tuple[date, Dict[str, Any]]] = []
        for row in instruments:
            if row.get("name") != spec.fo_name:
                continue
            if row.get("instrument_type") not in ("CE", "PE"):
                continue
            exp = self._parse_expiry(row.get("expiry"))
            if exp is None or exp < today:
                continue
            options.append((exp, row))

        if not options:
            raise RuntimeError(f"No active option instruments found for {spec.symbol} on {spec.fo_exchange}")

        nearest_expiry = min(exp for exp, _ in options)
        min_strike = atm - strikes_each_side * spec.strike_step
        max_strike = atm + strikes_each_side * spec.strike_step

        selected: List[Dict[str, Any]] = [
            row
            for exp, row in options
            if exp == nearest_expiry and min_strike <= float(row["strike"]) <= max_strike
        ]
        if not selected:
            raise RuntimeError(f"No strikes around ATM {atm} found for {spec.symbol} expiry {nearest_expiry}")

        quote_keys = [fut_qkey] + [f"{spec.fo_exchange}:{row['tradingsymbol']}" for row in selected]
        quotes_raw: Dict[str, Any] = {}
        for idx in range(0, len(quote_keys), 250):
            quotes_raw.update(self._retry_read(self._kite.quote, quote_keys[idx : idx + 250]))

        if self._ws is not None:
            tokens_to_sub = [int(fut_row["instrument_token"])] + [
                int(row["instrument_token"]) for row in selected
            ]
            self._ws.ensure_subscribed(tokens_to_sub)

        now = datetime.now()
        fq = quotes_raw.get(fut_qkey, {})
        fut_tok = int(fut_row["instrument_token"])
        self._symbol_token_map[fut_qkey] = fut_tok
        ws_fut_tick = self._ws.get_fresh_tick(fut_tok) if self._ws is not None else None
        fut_ltp = ws_fut_tick.ltp if ws_fut_tick else float(fq.get("last_price") or spot)
        fut_vol = ws_fut_tick.day_volume if ws_fut_tick else int(fq.get("volume") or 0)
        fut_oi = ws_fut_tick.oi if ws_fut_tick else int(fq.get("oi") or 0)
        if ws_fut_tick is None:
            self._aggregator.on_quote(fut_tok, fut_ltp, fut_vol, fut_oi, now)

        futures_contract = FuturesContract(
            tradingsymbol=fut_tsym,
            instrument_token=fut_tok,
            exchange=spec.fo_exchange,
            underlying=spec.symbol,
            expiry=self._parse_expiry(fut_row.get("expiry")) or today,
            lot_size=int(fut_row.get("lot_size") or spec.lot_size),
            ltp=fut_ltp,
            day_volume=fut_vol,
            oi=fut_oi,
        )

        calls: Dict[float, OptionQuote] = {}
        puts: Dict[float, OptionQuote] = {}

        for row in selected:
            tsym = str(row["tradingsymbol"])
            qkey = f"{spec.fo_exchange}:{tsym}"
            q = quotes_raw.get(qkey)
            if not q:
                continue

            tok = int(row["instrument_token"])
            self._symbol_token_map[qkey] = tok
            ws_tick = self._ws.get_fresh_tick(tok) if self._ws is not None else None

            if ws_tick is not None:
                ltp = ws_tick.ltp
                vol = ws_tick.day_volume
                oi = ws_tick.oi
                bid = ws_tick.bid
                ask = ws_tick.ask
            else:
                depth = q.get("depth") or {}
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                bid = float(buys[0]["price"]) if buys else 0.0
                ask = float(sells[0]["price"]) if sells else 0.0
                oi = int(q.get("oi") or 0)
                ltp = float(q.get("last_price") or 0.0)
                vol = int(q.get("volume") or 0)
                self._aggregator.on_quote(tok, ltp, vol, oi, now)

            baseline = self._baseline_oi.setdefault(tsym, oi)
            oi_change = oi - baseline

            opt_type = OptionType(str(row["instrument_type"]))
            strike = float(row["strike"])
            oq = OptionQuote(
                tradingsymbol=tsym,
                instrument_token=tok,
                exchange=spec.fo_exchange,
                underlying=spec.symbol,
                expiry=nearest_expiry,
                strike=strike,
                option_type=opt_type,
                lot_size=int(row.get("lot_size") or spec.lot_size),
                ltp=ltp,
                bid=bid,
                ask=ask,
                oi=oi,
                oi_change=oi_change,
                volume=vol,
                timestamp=now,
            )
            if opt_type == OptionType.CE:
                calls[strike] = oq
            else:
                puts[strike] = oq

        return OptionChainSnapshot(
            underlying=spec.symbol,
            spot_price=spot,
            futures_price=fut_ltp,
            expiry=nearest_expiry,
            atm_strike=atm,
            timestamp=now,
            futures=futures_contract,
            calls=calls,
            puts=puts,
        )

    def _throttle_historical(self) -> None:
        elapsed = time_mod.monotonic() - self._last_hist_call_ts
        if elapsed < self._hist_min_interval:
            time_mod.sleep(self._hist_min_interval - elapsed)
        self._last_hist_call_ts = time_mod.monotonic()

    def get_1m_bars(
        self,
        instrument_token: int,
        exchange: str,
        tradingsymbol: str,
        lookback_bars: int = 240,
    ) -> List[Bar1m]:
        if not self._aggregator.is_warmed_up(instrument_token):
            self._throttle_historical()
            to_dt = datetime.now()
            from_dt = to_dt - timedelta(days=4)
            try:
                candles = self._retry_read(
                    self._kite.historical_data,
                    instrument_token,
                    from_dt,
                    to_dt,
                    "minute",
                    oi=True,
                )
            except TypeError:
                candles = self._retry_read(
                    self._kite.historical_data,
                    instrument_token,
                    from_dt,
                    to_dt,
                    "minute",
                )
            except Exception:
                candles = []

            bars = [
                Bar1m(
                    timestamp=(
                        c["date"].replace(tzinfo=None)
                        if isinstance(c["date"], datetime)
                        else datetime.fromisoformat(str(c["date"])[:19])
                    ),
                    open=float(c["open"]),
                    high=float(c["high"]),
                    low=float(c["low"]),
                    close=float(c["close"]),
                    volume=int(c.get("volume") or 0),
                    oi=int(c.get("oi") or 0),
                )
                for c in candles
            ]
            self._aggregator.seed_history(instrument_token, bars)

        return self._aggregator.get_closed_bars(instrument_token, limit=lookback_bars)

    def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
        key = f"{exchange}:{tradingsymbol}"
        tok = self._symbol_token_map.get(key)
        if tok and self._ws is not None:
            ws_tick = self._ws.get_fresh_tick(tok)
            if ws_tick is not None and ws_tick.ltp > 0:
                return ws_tick.ltp
        resp = self._retry_read(self._kite.ltp, [key])
        return float(resp[key]["last_price"])

    def place_order(self, request: OrderRequest) -> OrderResult:
        order_id = str(
            self._kite.place_order(
                variety="regular",
                exchange=request.exchange,
                tradingsymbol=request.tradingsymbol,
                transaction_type=request.side.value,
                quantity=request.quantity,
                product=request.product.value,
                order_type=request.order_type.value,
                price=round_to_tick(request.price) if request.price > 0 else None,
                trigger_price=round_to_tick(request.trigger_price)
                if request.trigger_price > 0
                else None,
                tag=request.tag[:20],
            )
        )
        res = self.get_order_status(order_id)
        if res is not None:
            return res
        return OrderResult(
            order_id=order_id,
            status=OrderStatus.OPEN,
            tradingsymbol=request.tradingsymbol,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            average_price=request.price,
            timestamp=datetime.now(),
            tag=request.tag[:20],
            message="Kite order submitted",
        )

    def modify_order(
        self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0
    ) -> bool:
        kwargs: Dict[str, Any] = {"variety": "regular", "order_id": order_id}
        if trigger_price > 0:
            kwargs["trigger_price"] = round_to_tick(trigger_price)
        if price > 0:
            kwargs["price"] = round_to_tick(price)
        if quantity > 0:
            kwargs["quantity"] = int(quantity)
        self._kite.modify_order(**kwargs)
        return True

    def cancel_order(self, order_id: str) -> bool:
        self._kite.cancel_order(variety="regular", order_id=order_id)
        return True

    def get_order_status(self, order_id: str) -> Optional[OrderResult]:
        try:
            history = self._retry_read(self._kite.order_history, order_id)
        except Exception:
            return None
        if not history:
            return None
        latest = history[-1]
        raw_status = str(latest.get("status") or "OPEN").upper()
        status = OrderStatus[raw_status] if raw_status in OrderStatus.__members__ else OrderStatus.OPEN
        raw_side = str(latest.get("transaction_type") or "BUY").upper()
        side = Side[raw_side] if raw_side in Side.__members__ else Side.BUY
        raw_ot = str(latest.get("order_type") or "MARKET").upper()
        order_type = (
            OrderType.SLM
            if raw_ot == "SL-M"
            else (OrderType[raw_ot] if raw_ot in OrderType.__members__ else OrderType.MARKET)
        )
        return OrderResult(
            order_id=str(order_id),
            status=status,
            tradingsymbol=str(latest.get("tradingsymbol") or ""),
            side=side,
            order_type=order_type,
            quantity=int(latest.get("quantity") or 0),
            average_price=float(latest.get("average_price") or latest.get("price") or 0.0),
            timestamp=datetime.now(),
            tag=str(latest.get("tag") or ""),
            message=str(latest.get("status_message") or ""),
        )

    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        try:
            all_orders = self._retry_read(self._kite.orders)
        except Exception:
            return None
        for row in reversed(all_orders):
            if str(row.get("tag") or "") == tag[:20]:
                oid = str(row.get("order_id") or "")
                return self.get_order_status(oid)
        return None

    def get_net_positions(self) -> Dict[str, int]:
        pos_data = self._retry_read(self._kite.positions)
        net = pos_data.get("net") or []
        return {str(row["tradingsymbol"]): int(row.get("quantity") or 0) for row in net}

    def get_available_margin(self) -> float:
        margins = self._retry_read(self._kite.margins)
        equity = margins.get("equity") or {}
        avail = equity.get("available") or {}
        return float(avail.get("live_balance") or avail.get("cash") or 0.0)


class SimulatedMarketFeed(BrokerClient):
    """Realistic offline futures + weekly option-chain 1m simulator for testing."""

    _BASE_SPOTS: Dict[str, float] = {
        "NIFTY": 24350.0,
        "SENSEX": 80100.0,
        "BANKNIFTY": 52100.0,
        "FINNIFTY": 23800.0,
        "MIDCPNIFTY": 12650.0,
    }

    def __init__(
        self,
        capital_inr: float = 100_000.0,
        seed: int = 42,
        initial_1m_bars: int = 230,
        bias_by_underlying: Optional[Dict[str, float]] = None,
    ) -> None:
        self._rng = random.Random(seed)
        self._capital_inr = capital_inr
        self._initial_1m_bars = max(210, initial_1m_bars)
        self._bias = bias_by_underlying or {}
        self._fut_bars: Dict[str, List[Bar1m]] = {}
        self._opt_bars: Dict[int, List[Bar1m]] = {}
        self._last_quotes: Dict[str, float] = {}
        self._orders: Dict[str, OrderResult] = {}
        self._positions: Dict[str, int] = {}
        self._tick_count: int = 0

    def validate_session(self) -> bool:
        return True

    def _ensure_futures_history(self, spec: UnderlyingSpec) -> List[Bar1m]:
        if spec.symbol in self._fut_bars:
            return self._fut_bars[spec.symbol]

        base = self._BASE_SPOTS.get(spec.symbol, 20000.0)
        bars: List[Bar1m] = []
        # Anchor session bars so today >= 09:15 has plenty of bars AND yesterday warms up EMA(200)
        now = datetime.now().replace(second=0, microsecond=0)
        if now.time() < time(10, 0):
            # Generate trailing bars across yesterday/today
            start_ts = now - timedelta(minutes=self._initial_1m_bars)
        else:
            start_ts = now - timedelta(minutes=self._initial_1m_bars)

        price = base
        bias = self._bias.get(spec.symbol, 0.00015)

        for idx in range(self._initial_1m_bars):
            ts = start_ts + timedelta(minutes=idx)
            # Make last 3 bars have a realistic volume surge when bias != 0
            drift = bias + self._rng.gauss(0.0, 0.00045)
            open_p = round(price, 2)
            close_p = round(open_p * (1.0 + drift), 2)
            wick = abs(open_p * self._rng.uniform(0.00015, 0.0006))
            high_p = round(max(open_p, close_p) + wick, 2)
            low_p = round(min(open_p, close_p) - wick, 2)
            base_vol = int(self._rng.uniform(15_000, 35_000))
            if idx >= self._initial_1m_bars - 2:
                base_vol = int(base_vol * 2.1)
            bars.append(
                Bar1m(timestamp=ts, open=open_p, high=high_p, low=low_p, close=close_p, volume=base_vol)
            )
            price = close_p

        self._fut_bars[spec.symbol] = bars
        return bars

    def step_futures(self, spec: UnderlyingSpec, custom_return: Optional[float] = None) -> Bar1m:
        bars = self._ensure_futures_history(spec)
        prev = bars[-1]
        bias = self._bias.get(spec.symbol, 0.0002)
        ret = custom_return if custom_return is not None else bias + self._rng.gauss(0.0, 0.0006)
        open_p = prev.close
        close_p = round(open_p * (1.0 + ret), 2)
        wick = abs(open_p * self._rng.uniform(0.0001, 0.0005))
        vol = int(self._rng.uniform(22_000, 65_000))
        bar = Bar1m(
            timestamp=prev.timestamp + timedelta(minutes=1),
            open=open_p,
            high=round(max(open_p, close_p) + wick, 2),
            low=round(min(open_p, close_p) - wick, 2),
            close=close_p,
            volume=vol,
        )
        bars.append(bar)
        if len(bars) > 320:
            del bars[: len(bars) - 320]
        return bar

    def get_nearest_futures(self, spec: UnderlyingSpec) -> FuturesContract:
        bars = self._ensure_futures_history(spec)
        expiry = next_weekly_expiry(date.today(), spec.weekly_expiry_weekday)
        tsym = f"{spec.fo_name}{expiry.strftime('%y%b').upper()}FUT"
        tok = abs(hash(tsym)) % 10_000_000
        self._opt_bars[tok] = list(bars)
        return FuturesContract(
            tradingsymbol=tsym,
            instrument_token=tok,
            exchange=spec.fo_exchange,
            underlying=spec.symbol,
            expiry=expiry,
            lot_size=spec.lot_size,
            ltp=bars[-1].close,
            day_volume=sum(b.volume for b in bars[-40:]),
            oi=4_500_000,
        )

    def _build_option_1m_bars(
        self,
        fut_bars: List[Bar1m],
        strike: float,
        opt_type: OptionType,
        years_to_exp: float,
        iv: float,
    ) -> List[Bar1m]:
        out: List[Bar1m] = []
        for idx, fb in enumerate(fut_bars):
            o, _ = bs_option_price(fb.open, strike, years_to_exp, iv, opt_type)
            h, _ = bs_option_price(fb.high if opt_type == OptionType.CE else fb.low, strike, years_to_exp, iv, opt_type)
            l, _ = bs_option_price(fb.low if opt_type == OptionType.CE else fb.high, strike, years_to_exp, iv, opt_type)
            c, _ = bs_option_price(fb.close, strike, years_to_exp, iv, opt_type)
            vol = max(2_000, int(fb.volume * 0.45))
            if idx >= len(fut_bars) - 2:
                vol = int(vol * 1.9)
            out.append(
                Bar1m(
                    timestamp=fb.timestamp,
                    open=o,
                    high=max(o, h, l, c),
                    low=min(o, h, l, c),
                    close=c,
                    volume=vol,
                    oi=400_000,
                )
            )
        return out

    def get_weekly_option_chain(
        self, spec: UnderlyingSpec, strikes_each_side: int = 8
    ) -> OptionChainSnapshot:
        self._tick_count += 1
        bars = self._ensure_futures_history(spec)
        if self._tick_count > 1:
            self.step_futures(spec)

        futures = self.get_nearest_futures(spec)
        fut_price = bars[-1].close
        spot = round(fut_price * 0.9995, 2)
        prev_fut = bars[-2].close if len(bars) >= 2 else fut_price
        momentum = (fut_price - prev_fut) / max(prev_fut, 1.0)

        atm = round_to_strike(spot, spec.strike_step)
        expiry = next_weekly_expiry(date.today(), spec.weekly_expiry_weekday)
        days_left = max((expiry - date.today()).days, 1)
        years_to_exp = days_left / 365.0
        base_iv = 0.145 if spec.symbol != "SENSEX" else 0.155
        now = datetime.now()
        exp_tag = expiry.strftime("%y%b%d").upper()

        calls: Dict[float, OptionQuote] = {}
        puts: Dict[float, OptionQuote] = {}

        for offset in range(-strikes_each_side, strikes_each_side + 1):
            strike = atm + offset * spec.strike_step
            distance = abs(offset)
            skew_iv = base_iv + 0.005 * distance

            ce_ltp, ce_delta = bs_option_price(spot, strike, years_to_exp, skew_iv, OptionType.CE)
            pe_ltp, pe_delta = bs_option_price(spot, strike, years_to_exp, skew_iv + 0.01, OptionType.PE)

            ce_spread = max(0.05, round(ce_ltp * 0.004, 2))
            pe_spread = max(0.05, round(pe_ltp * 0.004, 2))

            ce_base_oi = int(max(120_000, 1_800_000 - distance * 140_000 + (300_000 if offset > 0 else 0)))
            pe_base_oi = int(max(120_000, 1_800_000 - distance * 140_000 + (300_000 if offset < 0 else 0)))
            if momentum >= 0:
                pe_oi_chg = int(180_000 * max(0.3, 1.0 - 0.1 * distance))
                ce_oi_chg = int(40_000 * max(0.2, 1.0 - 0.1 * distance))
            else:
                ce_oi_chg = int(180_000 * max(0.3, 1.0 - 0.1 * distance))
                pe_oi_chg = int(40_000 * max(0.2, 1.0 - 0.1 * distance))

            ce_vol = int(max(20_000, 950_000 - distance * 90_000))
            pe_vol = int(max(20_000, 950_000 - distance * 90_000))

            ce_tsym = f"{spec.fo_name}{exp_tag}{int(strike)}CE"
            pe_tsym = f"{spec.fo_name}{exp_tag}{int(strike)}PE"
            ce_tok = abs(hash(ce_tsym)) % 10_000_000
            pe_tok = abs(hash(pe_tsym)) % 10_000_000

            self._last_quotes[f"{spec.fo_exchange}:{ce_tsym}"] = ce_ltp
            self._last_quotes[f"{spec.fo_exchange}:{pe_tsym}"] = pe_ltp

            if distance <= 2:
                self._opt_bars[ce_tok] = self._build_option_1m_bars(
                    bars, strike, OptionType.CE, years_to_exp, skew_iv
                )
                self._opt_bars[pe_tok] = self._build_option_1m_bars(
                    bars, strike, OptionType.PE, years_to_exp, skew_iv + 0.01
                )

            calls[strike] = OptionQuote(
                tradingsymbol=ce_tsym,
                instrument_token=ce_tok,
                exchange=spec.fo_exchange,
                underlying=spec.symbol,
                expiry=expiry,
                strike=strike,
                option_type=OptionType.CE,
                lot_size=spec.lot_size,
                ltp=ce_ltp,
                bid=round(max(0.05, ce_ltp - ce_spread), 2),
                ask=round(ce_ltp + ce_spread, 2),
                oi=ce_base_oi + max(0, ce_oi_chg),
                oi_change=ce_oi_chg,
                volume=ce_vol,
                iv=round(skew_iv * 100.0, 2),
                delta=ce_delta,
                timestamp=now,
            )
            puts[strike] = OptionQuote(
                tradingsymbol=pe_tsym,
                instrument_token=pe_tok,
                exchange=spec.fo_exchange,
                underlying=spec.symbol,
                expiry=expiry,
                strike=strike,
                option_type=OptionType.PE,
                lot_size=spec.lot_size,
                ltp=pe_ltp,
                bid=round(max(0.05, pe_ltp - pe_spread), 2),
                ask=round(pe_ltp + pe_spread, 2),
                oi=pe_base_oi + max(0, pe_oi_chg),
                oi_change=pe_oi_chg,
                volume=pe_vol,
                iv=round((skew_iv + 0.01) * 100.0, 2),
                delta=pe_delta,
                timestamp=now,
            )

        return OptionChainSnapshot(
            underlying=spec.symbol,
            spot_price=spot,
            futures_price=fut_price,
            expiry=expiry,
            atm_strike=atm,
            timestamp=now,
            futures=futures,
            calls=calls,
            puts=puts,
        )

    def get_1m_bars(
        self,
        instrument_token: int,
        exchange: str,
        tradingsymbol: str,
        lookback_bars: int = 240,
    ) -> List[Bar1m]:
        return list(self._opt_bars.get(instrument_token, [])[-lookback_bars:])

    def get_quote_ltp(self, exchange: str, tradingsymbol: str) -> float:
        return self._last_quotes.get(f"{exchange}:{tradingsymbol}", 100.0)

    def place_order(self, request: OrderRequest) -> OrderResult:
        oid = f"SIM-{uuid.uuid4().hex[:10].upper()}"
        if request.order_type in (OrderType.SL, OrderType.SLM):
            res = OrderResult(
                order_id=oid,
                status=OrderStatus.OPEN,
                tradingsymbol=request.tradingsymbol,
                side=request.side,
                order_type=request.order_type,
                quantity=request.quantity,
                average_price=request.trigger_price or request.price,
                timestamp=datetime.now(),
                tag=request.tag,
                message="Simulated resting SL",
            )
            self._orders[oid] = res
            return res

        ltp = self.get_quote_ltp(request.exchange, request.tradingsymbol)
        fill_price = request.price if request.price > 0 else ltp
        res = OrderResult(
            order_id=oid,
            status=OrderStatus.COMPLETE,
            tradingsymbol=request.tradingsymbol,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            average_price=round(fill_price, 2),
            timestamp=datetime.now(),
            tag=request.tag,
            message="Simulated fill",
        )
        self._orders[oid] = res
        delta = request.quantity if request.side == Side.BUY else -request.quantity
        self._positions[request.tradingsymbol] = self._positions.get(request.tradingsymbol, 0) + delta
        return res

    def modify_order(
        self, order_id: str, trigger_price: float = 0.0, price: float = 0.0, quantity: int = 0
    ) -> bool:
        existing = self._orders.get(order_id)
        if not existing or existing.status != OrderStatus.OPEN:
            return False
        self._orders[order_id] = OrderResult(
            order_id=existing.order_id,
            status=existing.status,
            tradingsymbol=existing.tradingsymbol,
            side=existing.side,
            order_type=existing.order_type,
            quantity=quantity if quantity > 0 else existing.quantity,
            average_price=trigger_price or price or existing.average_price,
            timestamp=datetime.now(),
            tag=existing.tag,
            message="Modified SL",
        )
        return True

    def cancel_order(self, order_id: str) -> bool:
        existing = self._orders.get(order_id)
        if not existing or existing.status != OrderStatus.OPEN:
            return False
        self._orders[order_id] = OrderResult(
            order_id=existing.order_id,
            status=OrderStatus.CANCELLED,
            tradingsymbol=existing.tradingsymbol,
            side=existing.side,
            order_type=existing.order_type,
            quantity=existing.quantity,
            average_price=existing.average_price,
            timestamp=datetime.now(),
            tag=existing.tag,
            message="Cancelled",
        )
        return True

    def get_order_status(self, order_id: str) -> Optional[OrderResult]:
        return self._orders.get(order_id)

    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        for res in reversed(list(self._orders.values())):
            if res.tag == tag:
                return res
        return None

    def get_net_positions(self) -> Dict[str, int]:
        return dict(self._positions)

    def get_available_margin(self) -> float:
        return self._capital_inr
