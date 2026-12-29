"""Core domain models for Option-Bot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class BotMode(str, Enum):
    PAPER = "paper"
    LIVE = "live"


class OptionType(str, Enum):
    CE = "CE"
    PE = "PE"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class ProductType(str, Enum):
    MIS = "MIS"
    NRML = "NRML"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"
    SLM = "SL-M"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    COMPLETE = "COMPLETE"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class SignalDirection(str, Enum):
    BULLISH_CE = "BULLISH_CE"
    BEARISH_PE = "BEARISH_PE"
    NEUTRAL = "NEUTRAL"


@dataclass(frozen=True)
class Bar1m:
    """1-minute OHLCV bar for spot, nearest futures, or option contract."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int = 0
    oi: int = 0


# Backward-compatible alias
SpotBar = Bar1m
Bar5m = Bar1m


@dataclass(frozen=True)
class FuturesContract:
    """Nearest active futures contract used for real underlying volume and VWAP."""

    tradingsymbol: str
    instrument_token: int
    exchange: str
    underlying: str
    expiry: date
    lot_size: int
    ltp: float
    day_volume: int
    oi: int


@dataclass(frozen=True)
class OptionQuote:
    """Live or simulated quote for a single weekly option contract."""

    tradingsymbol: str
    instrument_token: int
    exchange: str
    underlying: str
    expiry: date
    strike: float
    option_type: OptionType
    lot_size: int
    ltp: float
    bid: float
    ask: float
    oi: int
    oi_change: int
    volume: int
    iv: float = 0.0
    delta: float = 0.0
    timestamp: Optional[datetime] = None

    @property
    def mid_price(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.ltp

    @property
    def spread_pct(self) -> float:
        if self.ltp <= 0 or self.bid <= 0 or self.ask <= 0:
            return 0.0
        return ((self.ask - self.bid) / self.ltp) * 100.0


@dataclass
class OptionChainSnapshot:
    """Normalized weekly option chain snapshot around ATM for one underlying."""

    underlying: str
    spot_price: float
    futures_price: float
    expiry: date
    atm_strike: float
    timestamp: datetime
    futures: Optional[FuturesContract] = None
    calls: Dict[float, OptionQuote] = field(default_factory=dict)
    puts: Dict[float, OptionQuote] = field(default_factory=dict)

    def sorted_strikes(self) -> List[float]:
        return sorted(set(self.calls.keys()) | set(self.puts.keys()))

    def get_quote(self, strike: float, option_type: OptionType) -> Optional[OptionQuote]:
        book = self.calls if option_type == OptionType.CE else self.puts
        return book.get(strike)


@dataclass(frozen=True)
class ChainMetrics:
    """Computed OI, PCR, Max Pain, and support/resistance walls."""

    underlying: str
    expiry: date
    spot_price: float
    futures_price: float
    atm_strike: float
    total_ce_oi: int
    total_pe_oi: int
    total_ce_oi_change: int
    total_pe_oi_change: int
    total_ce_volume: int
    total_pe_volume: int
    pcr_oi: float
    pcr_volume: float
    max_pain_strike: float
    resistance_strike: float
    support_strike: float


@dataclass(frozen=True)
class TradeSignal:
    """Actionable signal produced by the two-stage strategy."""

    underlying: str
    direction: SignalDirection
    option_type: OptionType
    contract: OptionQuote
    entry_price: float
    stop_loss: float
    target: float
    confidence: float
    reason: str
    timestamp: datetime
    metadata: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ArmedTrigger:
    """Pre-calculated ATM/ITM option entry trigger armed for instant WebSocket execution."""

    underlying: str
    direction: SignalDirection
    option_type: OptionType
    contract: OptionQuote
    priority: int  # 0 = ATM (highest priority), 1 = 1-step ITM
    trigger_price: float
    top_ma_label: str
    opt_vwap: float
    opt_vol_avg: float
    last_closed_opt_vol: int
    fut_token: int
    fut_vol_avg: float
    last_closed_fut_vol: int
    confidence: float
    reasons: Tuple[str, ...]
    metadata: Dict[str, Any] = field(default_factory=dict)
    armed_at: Optional[datetime] = None


@dataclass(frozen=True)
class OrderRequest:
    """Broker-agnostic order request."""

    tradingsymbol: str
    exchange: str
    side: Side
    quantity: int
    product: ProductType = ProductType.NRML
    order_type: OrderType = OrderType.MARKET
    price: float = 0.0
    trigger_price: float = 0.0
    tag: str = "zbot"


@dataclass(frozen=True)
class OrderResult:
    """Execution response from paper or live broker."""

    order_id: str
    status: OrderStatus
    tradingsymbol: str
    side: Side
    order_type: OrderType
    quantity: int
    average_price: float
    timestamp: datetime
    tag: str = "zbot"
    message: str = ""


@dataclass
class Position:
    """Tracked open option-buying position with optional broker-side SL order."""

    position_id: str
    underlying: str
    tradingsymbol: str
    exchange: str
    expiry: date
    strike: float
    option_type: OptionType
    quantity: int
    lot_size: int
    entry_price: float
    current_price: float
    stop_loss: float
    target: float
    highest_price: float
    trailing_active: bool
    opened_at: datetime
    entry_order_id: str
    initial_quantity: int = 0
    partial_profit_booked: bool = False
    tp2_profit_booked: bool = False
    partial_realized_pnl: float = 0.0
    broker_sl_order_id: Optional[str] = None
    manual_override: bool = False
    reason: str = ""
    closed_at: Optional[datetime] = None
    exit_price: Optional[float] = None
    exit_reason: str = ""
    realized_pnl: float = 0.0
    charges: float = 0.0

    @property
    def is_open(self) -> bool:
        return self.closed_at is None

    @property
    def unrealized_pnl(self) -> float:
        return (self.current_price - self.entry_price) * self.quantity

    @property
    def pnl_pct(self) -> float:
        if self.entry_price <= 0:
            return 0.0
        return ((self.current_price - self.entry_price) / self.entry_price) * 100.0
