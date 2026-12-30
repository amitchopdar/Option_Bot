"""Real-time KiteTicker WebSocket feed feeding live ticks into Candle1mAggregator."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from .candle_aggregator import Candle1mAggregator, Candle5mAggregator
from .volumetric_order_blocks import IST, to_ist


@dataclass(frozen=True)
class LiveTick:
    instrument_token: int
    ltp: float
    day_volume: int
    oi: int
    bid: float
    ask: float
    timestamp: datetime


class KiteWebSocketFeed:
    """Manages KiteTicker subscriptions and thread-safe live tick cache."""

    def __init__(
        self,
        api_key: str,
        access_token: str,
        aggregator: Candle1mAggregator,
        ticker_instance: Optional[Any] = None,
        logger: Optional[logging.Logger] = None,
        aggregator_5m: Optional[Candle5mAggregator] = None,
    ) -> None:
        self._log = logger or logging.getLogger("zerodha_bot.ws")
        self._aggregator = aggregator
        self._aggregator_5m = aggregator_5m
        self._lock = threading.Lock()
        self._ticks: Dict[int, LiveTick] = {}
        self._subscribed_tokens: Set[int] = set()
        self._connected = False
        self._stopped = False
        self._tick_callback: Optional[Callable[[LiveTick], None]] = None

        if ticker_instance is not None:
            self._kws = ticker_instance
        else:
            try:
                from kiteconnect import KiteTicker  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "kiteconnect package is not installed. Run: pip install kiteconnect"
                ) from exc
            self._kws = KiteTicker(api_key, access_token)

        self._kws.on_ticks = self._on_ticks
        self._kws.on_connect = self._on_connect
        self._kws.on_close = self._on_close
        self._kws.on_error = self._on_error

    def set_tick_callback(self, callback: Optional[Callable[[LiveTick], None]]) -> None:
        """Register an optional listener invoked on each valid incoming LiveTick."""
        self._tick_callback = callback

    @property
    def is_connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        self._stopped = False
        self._kws.connect(threaded=True)

    def stop(self) -> None:
        self._stopped = True
        self._connected = False
        try:
            self._kws.close()
        except Exception:
            pass

    def ensure_subscribed(self, tokens: Iterable[int]) -> None:
        new_tokens: List[int] = []
        with self._lock:
            for tok in tokens:
                if tok > 0 and tok not in self._subscribed_tokens:
                    self._subscribed_tokens.add(tok)
                    new_tokens.append(tok)

        if new_tokens and self._connected:
            try:
                self._kws.subscribe(new_tokens)
                self._kws.set_mode(self._kws.MODE_FULL, new_tokens)
            except Exception as exc:
                self._log.warning("WebSocket subscribe failed: %s", exc)

    def get_fresh_tick(self, token: int, max_age_seconds: float = 10.0) -> Optional[LiveTick]:
        with self._lock:
            tick = self._ticks.get(token)
        if tick is None:
            return None
        age = (datetime.now() - tick.timestamp).total_seconds()
        if age > max_age_seconds:
            return None
        return tick

    def _on_connect(self, ws: Any, response: Any) -> None:
        self._connected = True
        with self._lock:
            tokens = list(self._subscribed_tokens)
        if tokens:
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
        self._log.info("KiteTicker WebSocket connected (%d subscribed tokens)", len(tokens))

    def _on_close(self, ws: Any, code: int, reason: str) -> None:
        self._connected = False
        if not self._stopped:
            self._log.warning("KiteTicker WebSocket closed (%s: %s)", code, reason)

    def _on_error(self, ws: Any, code: int, reason: str) -> None:
        self._log.warning("KiteTicker WebSocket error (%s: %s)", code, reason)

    def _on_ticks(self, ws: Any, ticks: List[Dict[str, Any]]) -> None:
        now = datetime.now(IST).replace(tzinfo=None)
        for t in ticks:
            tok = int(t.get("instrument_token") or 0)
            if tok <= 0:
                continue
            ltp = float(t.get("last_price") or 0.0)
            vol = int(t.get("volume_traded") or t.get("volume") or 0)
            oi = int(t.get("oi") or 0)
            depth = t.get("depth") or {}
            buys = depth.get("buy") or []
            sells = depth.get("sell") or []
            bid = float(buys[0]["price"]) if buys else 0.0
            ask = float(sells[0]["price"]) if sells else 0.0
            ts = t.get("exchange_timestamp") or t.get("last_trade_time") or now
            if isinstance(ts, datetime) and ts.tzinfo is not None:
                ts = ts.replace(tzinfo=None)
            elif not isinstance(ts, datetime):
                ts = now

            if ltp > 0:
                self._aggregator.on_quote(tok, ltp, vol, oi, ts)
                if self._aggregator_5m is not None:
                    self._aggregator_5m.on_quote(tok, ltp, vol, oi, to_ist(ts))

            tick = LiveTick(
                instrument_token=tok,
                ltp=ltp,
                day_volume=vol,
                oi=oi,
                bid=bid,
                ask=ask,
                timestamp=now,
            )
            with self._lock:
                self._ticks[tok] = tick
            if self._tick_callback is not None and ltp > 0:
                try:
                    self._tick_callback(tick)
                except Exception:
                    pass
