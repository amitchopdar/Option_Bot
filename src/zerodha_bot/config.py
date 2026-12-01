"""Configuration loader and underlying registry."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Dict, List, Optional

from .models import BotMode, ProductType


@dataclass(frozen=True)
class UnderlyingSpec:
    """Specification for a tradeable index weekly/monthly option chain."""

    symbol: str
    spot_symbol: str
    fo_exchange: str
    fo_name: str
    strike_step: float
    lot_size: int
    freeze_qty: int
    weekly_expiry_weekday: int


DEFAULT_UNDERLYINGS: Dict[str, UnderlyingSpec] = {
    "NIFTY": UnderlyingSpec(
        symbol="NIFTY",
        spot_symbol="NSE:NIFTY 50",
        fo_exchange="NFO",
        fo_name="NIFTY",
        strike_step=50.0,
        lot_size=65,
        freeze_qty=1800,
        weekly_expiry_weekday=3,
    ),
    "SENSEX": UnderlyingSpec(
        symbol="SENSEX",
        spot_symbol="BSE:SENSEX",
        fo_exchange="BFO",
        fo_name="SENSEX",
        strike_step=100.0,
        lot_size=20,
        freeze_qty=1000,
        weekly_expiry_weekday=1,
    ),
    "BANKNIFTY": UnderlyingSpec(
        symbol="BANKNIFTY",
        spot_symbol="NSE:NIFTY BANK",
        fo_exchange="NFO",
        fo_name="BANKNIFTY",
        strike_step=100.0,
        lot_size=30,
        freeze_qty=900,
        weekly_expiry_weekday=2,
    ),
    "FINNIFTY": UnderlyingSpec(
        symbol="FINNIFTY",
        spot_symbol="NSE:NIFTY FIN SERVICE",
        fo_exchange="NFO",
        fo_name="FINNIFTY",
        strike_step=50.0,
        lot_size=65,
        freeze_qty=1800,
        weekly_expiry_weekday=1,
    ),
    "MIDCPNIFTY": UnderlyingSpec(
        symbol="MIDCPNIFTY",
        spot_symbol="NSE:NIFTY MID SELECT",
        fo_exchange="NFO",
        fo_name="MIDCPNIFTY",
        strike_step=25.0,
        lot_size=120,
        freeze_qty=2800,
        weekly_expiry_weekday=0,
    ),
}


@dataclass(frozen=True)
class RiskConfig:
    lots_per_trade: int = 1
    max_daily_loss_inr: float = 5_000.0
    max_open_positions: int = 1
    max_trades_per_day: int = 60
    cooldown_after_sl_seconds: int = 300


@dataclass(frozen=True)
class StrategyConfig:
    candidate_strike_offsets: tuple[int, ...] = (0, 1, 2)  # 0=ATM, 1=+50/-50, 2=+100/-100 on NIFTY
    strike_offset_steps: int = 0
    chain_strikes_each_side: int = 8
    min_option_oi: int = 50_000
    min_option_volume: int = 5_000
    max_bid_ask_spread_pct: float = 2.5
    min_option_premium: float = 20.0
    max_option_premium: float = 400.0
    stop_loss_pct: float = 20.0
    trailing_trigger_pct: float = 15.0
    trailing_sl_offset_pct: float = 10.0
    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    rsi_bull_min: float = 54.0
    rsi_bull_max: float = 78.0
    rsi_bear_min: float = 22.0
    rsi_bear_max: float = 46.0
    pcr_bull_min: float = 1.05
    pcr_bear_max: float = 0.95
    min_confidence: float = 0.60
    # Stage 2: 1-minute option chart confirmation & split volume ratios
    option_volume_surge_multiplier: float = 1.5
    futures_volume_surge_multiplier: float = 1.0
    volume_avg_period: int = 20
    crossover_lookback_bars: int = 2


@dataclass(frozen=True)
class BotConfig:
    mode: BotMode = BotMode.PAPER
    use_simulated_feed: bool = False
    underlyings: List[str] = field(default_factory=lambda: ["NIFTY"])
    underlying_specs: Dict[str, UnderlyingSpec] = field(default_factory=lambda: dict(DEFAULT_UNDERLYINGS))
    product: ProductType = ProductType.NRML
    kite_api_key: str = ""
    kite_api_secret: str = ""
    kite_access_token: str = ""
    poll_interval_seconds: int = 15
    market_open_time: time = time(9, 20)
    no_new_entry_after: time = time(15, 30)
    square_off_time: time = time(15, 39)
    eod_report_time: time = time(15, 41)
    respect_market_hours: bool = True
    use_marketable_limit: bool = False
    limit_slippage_buffer_pct: float = 0.5
    entry_fill_timeout_seconds: float = 4.0
    entry_fill_poll_interval_seconds: float = 0.5
    enable_broker_sl_order: bool = True
    broker_sl_order_type: str = "SL"  # "SL" (with protection buffer) | "SL-M"
    broker_sl_limit_buffer_pct: float = 2.0
    enable_websocket: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    db_path: str = "data/zerodha_bot.sqlite"
    instruments_cache_dir: str = "data/cache"
    log_level: str = "INFO"
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)


def _parse_time(value: str, fallback: time) -> time:
    try:
        parts = value.strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        return fallback


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_env_file(env_path: Path) -> Dict[str, str]:
    """Load key=value pairs from a .env file without requiring external deps."""
    parsed: Dict[str, str] = {}
    if not env_path.exists():
        return parsed
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        parsed[key.strip()] = val.strip().strip('"').strip("'")
    return parsed


def load_config(env_path: Optional[Path] = None, overrides: Optional[Dict[str, str]] = None) -> BotConfig:
    """Build BotConfig from .env file, process environment, and optional overrides."""
    file_vars = load_env_file(env_path) if env_path else {}
    merged: Dict[str, str] = {**file_vars, **os.environ}
    if overrides:
        merged.update({k: v for k, v in overrides.items() if v is not None})

    def get_str(key: str, default: str) -> str:
        return merged.get(key, default)

    def get_float(key: str, default: float) -> float:
        raw = merged.get(key)
        return float(raw) if raw not in (None, "") else default

    def get_int(key: str, default: int) -> int:
        raw = merged.get(key)
        return int(raw) if raw not in (None, "") else default

    mode_raw = get_str("BOT_MODE", "paper").strip().lower()
    mode = BotMode(mode_raw) if mode_raw in {"paper", "live"} else BotMode.PAPER

    product_raw = get_str("PRODUCT_TYPE", "NRML").strip().upper()
    product = ProductType(product_raw) if product_raw in {"MIS", "NRML"} else ProductType.NRML

    underlyings_raw = get_str("UNDERLYINGS", "NIFTY")
    underlyings = [u.strip().upper() for u in underlyings_raw.split(",") if u.strip()]

    specs = dict(DEFAULT_UNDERLYINGS)
    lot_overrides_raw = merged.get("LOT_SIZE_OVERRIDES", "").strip()
    if lot_overrides_raw:
        try:
            lot_map = json.loads(lot_overrides_raw)
            for sym, lot in lot_map.items():
                key = sym.upper()
                if key in specs:
                    cur = specs[key]
                    specs[key] = UnderlyingSpec(
                        symbol=cur.symbol,
                        spot_symbol=cur.spot_symbol,
                        fo_exchange=cur.fo_exchange,
                        fo_name=cur.fo_name,
                        strike_step=cur.strike_step,
                        lot_size=int(lot),
                        freeze_qty=cur.freeze_qty,
                        weekly_expiry_weekday=cur.weekly_expiry_weekday,
                    )
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    for sym in underlyings:
        if sym not in specs:
            raise ValueError(f"Unsupported underlying '{sym}'. Supported: {sorted(specs.keys())}")

    offsets_raw = get_str("CANDIDATE_STRIKE_OFFSETS", "0,1,2")
    candidate_offsets = tuple(int(x.strip()) for x in offsets_raw.split(",") if x.strip()) or (0, 1, 2)

    sl_order_type = get_str("BROKER_SL_ORDER_TYPE", "SL").strip().upper()
    if sl_order_type not in {"SL", "SL-M"}:
        sl_order_type = "SL"

    risk = RiskConfig(
        lots_per_trade=max(1, get_int("LOTS_PER_TRADE", 1)),
        max_daily_loss_inr=get_float("MAX_DAILY_LOSS_INR", 5_000.0),
        max_open_positions=max(1, get_int("MAX_OPEN_POSITIONS", 1)),
        max_trades_per_day=get_int("MAX_TRADES_PER_DAY", 60),
        cooldown_after_sl_seconds=get_int("COOLDOWN_AFTER_SL_SECONDS", 300),
    )

    strategy = StrategyConfig(
        candidate_strike_offsets=candidate_offsets,
        strike_offset_steps=get_int("STRIKE_OFFSET_STEPS", 0),
        chain_strikes_each_side=get_int("CHAIN_STRIKES_EACH_SIDE", 8),
        min_option_oi=get_int("MIN_OPTION_OI", 50_000),
        min_option_volume=get_int("MIN_OPTION_VOLUME", 5_000),
        max_bid_ask_spread_pct=get_float("MAX_BID_ASK_SPREAD_PCT", 2.5),
        min_option_premium=get_float("MIN_OPTION_PREMIUM", 20.0),
        max_option_premium=get_float("MAX_OPTION_PREMIUM", 400.0),
        stop_loss_pct=get_float("STOP_LOSS_PCT", 20.0),
        trailing_trigger_pct=get_float("TRAILING_TRIGGER_PCT", 15.0),
        trailing_sl_offset_pct=get_float("TRAILING_SL_OFFSET_PCT", 10.0),
        ema_fast=get_int("EMA_FAST", 9),
        ema_slow=get_int("EMA_SLOW", 21),
        rsi_period=get_int("RSI_PERIOD", 14),
        rsi_bull_min=get_float("RSI_BULL_MIN", 54.0),
        rsi_bull_max=get_float("RSI_BULL_MAX", 78.0),
        rsi_bear_min=get_float("RSI_BEAR_MIN", 22.0),
        rsi_bear_max=get_float("RSI_BEAR_MAX", 46.0),
        pcr_bull_min=get_float("PCR_BULL_MIN", 1.05),
        pcr_bear_max=get_float("PCR_BEAR_MAX", 0.95),
        min_confidence=get_float("MIN_CONFIDENCE", 0.60),
        option_volume_surge_multiplier=get_float(
            "OPTION_VOLUME_SURGE_MULTIPLIER",
            get_float("VOLUME_SURGE_MULTIPLIER", 1.5),
        ),
        futures_volume_surge_multiplier=get_float("FUTURES_VOLUME_SURGE_MULTIPLIER", 1.0),
        volume_avg_period=get_int("VOLUME_AVG_PERIOD", 20),
        crossover_lookback_bars=max(1, get_int("CROSSOVER_LOOKBACK_BARS", 2)),
    )

    return BotConfig(
        mode=mode,
        use_simulated_feed=_parse_bool(merged.get("USE_SIMULATED_FEED"), False),
        underlyings=underlyings,
        underlying_specs=specs,
        product=product,
        kite_api_key=get_str("KITE_API_KEY", ""),
        kite_api_secret=get_str("KITE_API_SECRET", ""),
        kite_access_token=get_str("KITE_ACCESS_TOKEN", ""),
        poll_interval_seconds=get_int("POLL_INTERVAL_SECONDS", 15),
        market_open_time=_parse_time(get_str("MARKET_OPEN_TIME", "09:20"), time(9, 20)),
        no_new_entry_after=_parse_time(get_str("NO_NEW_ENTRY_AFTER", "15:30"), time(15, 30)),
        square_off_time=_parse_time(get_str("SQUARE_OFF_TIME", "15:39"), time(15, 39)),
        eod_report_time=_parse_time(get_str("EOD_REPORT_TIME", "15:41"), time(15, 41)),
        respect_market_hours=_parse_bool(merged.get("RESPECT_MARKET_HOURS"), True),
        use_marketable_limit=_parse_bool(merged.get("USE_MARKETABLE_LIMIT"), False),
        limit_slippage_buffer_pct=get_float("LIMIT_SLIPPAGE_BUFFER_PCT", 0.5),
        entry_fill_timeout_seconds=get_float("ENTRY_FILL_TIMEOUT_SECONDS", 4.0),
        entry_fill_poll_interval_seconds=get_float("ENTRY_FILL_POLL_INTERVAL_SECONDS", 0.5),
        enable_broker_sl_order=_parse_bool(merged.get("ENABLE_BROKER_SL_ORDER"), True),
        broker_sl_order_type=sl_order_type,
        broker_sl_limit_buffer_pct=get_float("BROKER_SL_LIMIT_BUFFER_PCT", 2.0),
        enable_websocket=_parse_bool(merged.get("ENABLE_WEBSOCKET"), False),
        telegram_bot_token=get_str("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=get_str("TELEGRAM_CHAT_ID", ""),
        db_path=get_str("DB_PATH", "data/zerodha_bot.sqlite"),
        instruments_cache_dir=get_str("INSTRUMENTS_CACHE_DIR", "data/cache"),
        log_level=get_str("LOG_LEVEL", "INFO").upper(),
        risk=risk,
        strategy=strategy,
    )
