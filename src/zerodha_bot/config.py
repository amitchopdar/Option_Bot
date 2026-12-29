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
    lots_per_trade: int = 4
    lots_by_underlying: Dict[str, int] = field(
        default_factory=lambda: {"NIFTY": 4, "SENSEX": 6, "BANKNIFTY": 6}
    )
    min_margin_buffer_inr: float = 1_000.0
    max_daily_loss_inr: float = 5_000.0
    max_open_positions: int = 3
    max_trades_per_day: int = 60
    cooldown_after_sl_seconds: int = 300


@dataclass(frozen=True)
class StrategyConfig:
    entry_mode: str = "MOMENTUM_SPIKE"  # MOMENTUM_SPIKE | STAGE2_MA
    exit_mode: str = "INR_PROFIT_STAIRCASE"  # INR_PROFIT_STAIRCASE | CHANDELIER
    expiry_filter_enabled: bool = True
    spot_strike_range_by_underlying: Dict[str, float] = field(
        default_factory=lambda: {"NIFTY": 200.0, "SENSEX": 1200.0, "BANKNIFTY": 1100.0}
    )
    spike_window_seconds: int = 60
    spike_base_min_price: float = 20.0
    spike_base_max_price: float = 80.0
    spike_tier1_max_price: float = 30.0
    spike_tier1_pct: float = 50.0
    spike_tier2_max_price: float = 50.0
    spike_tier2_pct: float = 40.0
    spike_tier3_max_price: float = 80.0
    spike_tier3_pct: float = 30.0
    require_entry_above_ema10: bool = True
    profit_breakeven_inr: float = 1_500.0
    profit_trail_start_inr: float = 2_500.0
    profit_trail_step_inr: float = 2_000.0
    profit_trail_lock_inr: float = 500.0
    profit_ema20_switch_inr: float = 5_000.0
    candidate_strike_offsets: tuple[int, ...] = (0, -1)  # 0=ATM, -1=1-step ITM (used in STAGE2_MA)
    strike_offset_steps: int = 0
    chain_strikes_each_side: int = 13
    min_option_oi: int = 50_000
    min_option_volume: int = 5_000
    max_bid_ask_spread_pct: float = 2.5
    min_option_premium: float = 20.0
    max_option_premium: float = 400.0
    stop_loss_pct: float = 12.0
    max_stop_loss_pts: float = 20.0
    breakeven_trigger_pct: float = 4.0
    breakeven_max_trigger_pts: float = 8.0
    breakeven_slippage_buffer_pts: float = 1.0
    trailing_trigger_pct: float = 12.0
    trailing_max_trigger_pts: float = 15.0
    trailing_sl_offset_pct: float = 10.0
    breakeven_buffer_pct: float = 2.0
    chandelier_atr_period: int = 14
    chandelier_lookback: int = 14
    chandelier_mult_base: float = 2.0
    chandelier_tighten_pct: float = 30.0
    chandelier_tighten_max_pts: float = 40.0
    chandelier_mult_tight: float = 1.2
    partial_tp_trigger_pct: float = 50.0
    partial_tp_book_pct: float = 50.0
    partial_tp2_trigger_pct: float = 80.0
    partial_tp2_book_pct: float = 50.0
    runner_min_lots: int = 2
    runner_trail_timeframe: str = "5m"  # "5m" (5m EMA20 for runners) | "1m"
    hard_tp_pct: float = 0.0
    exit_ema10_mode: str = "OFF"  # OFF | PRE_TRAILING | ALWAYS
    stage1_bias_mode: str = "DUAL"  # DUAL (arm/eval both CE & PE) | STRICT (Stage 1 single-side lock)
    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    rsi_bull_min: float = 54.0
    rsi_bull_max: float = 78.0
    rsi_bear_min: float = 22.0
    rsi_bear_max: float = 46.0
    pcr_bull_min: float = 1.05
    pcr_bear_max: float = 0.95
    min_confidence: float = 0.55
    # Stage 2: 1-minute option chart confirmation & split volume ratios
    option_volume_surge_multiplier: float = 1.2
    futures_volume_surge_multiplier: float = 1.0
    volume_avg_period: int = 20
    crossover_lookback_bars: int = 6
    ma_below_lookback_bars: int = 15
    ma_below_min_bars: int = 12
    ma_below_min_count: int = 3


@dataclass(frozen=True)
class VolumetricOBConfig:
    enabled: bool = True
    mode: str = "SHADOW"  # OFF | SHADOW | FILTER_ONLY | CONFLUENCE
    buffer_pts: float = 15.0
    atr_period: int = 14
    atr_mult: float = 1.4
    vol_sma_period: int = 20
    vol_mult: float = 1.5
    swing_lookback: int = 4
    max_impulse_candles: int = 3
    use_full_wick: bool = False
    lookback_days: int = 5
    max_age_sessions: int = 4
    max_zones_per_side: int = 3
    stale_timeout_sec: int = 420
    fail_mode: str = "OPEN"  # OPEN | CLOSED
    rollover_on_expiry: bool = True
    rollover_time_ist: time = time(14, 0)
    rollover_by_volume: bool = True
    confluence_boost: float = 0.12
    state_dir: str = "data/ob_state"


@dataclass(frozen=True)
class BotConfig:
    mode: BotMode = BotMode.PAPER
    use_simulated_feed: bool = False
    underlyings: List[str] = field(default_factory=lambda: ["BANKNIFTY", "NIFTY", "SENSEX"])
    underlying_specs: Dict[str, UnderlyingSpec] = field(default_factory=lambda: dict(DEFAULT_UNDERLYINGS))
    product: ProductType = ProductType.NRML
    kite_api_key: str = ""
    kite_api_secret: str = ""
    kite_access_token: str = ""
    poll_interval_seconds: int = 5
    market_open_time: time = time(9, 15)
    no_new_entry_after: time = time(15, 30)
    expiry_day_no_new_entry_after: time = time(14, 30)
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
    enable_websocket: bool = True
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    db_path: str = "data/zerodha_bot.sqlite"
    instruments_cache_dir: str = "data/cache"
    log_level: str = "INFO"
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    volumetric_ob: VolumetricOBConfig = field(default_factory=VolumetricOBConfig)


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

    underlyings_raw = get_str("UNDERLYINGS", "BANKNIFTY,NIFTY,SENSEX")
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

    offsets_raw = get_str("CANDIDATE_STRIKE_OFFSETS", "0,-1")
    candidate_offsets = tuple(int(x.strip()) for x in offsets_raw.split(",") if x.strip()) or (0, -1)

    exit_ema10_raw = get_str("EXIT_EMA10_MODE", "OFF").strip().upper()
    exit_ema10_mode = exit_ema10_raw if exit_ema10_raw in {"OFF", "PRE_TRAILING", "ALWAYS"} else "OFF"
    stage1_bias_raw = get_str("STAGE1_BIAS_MODE", "DUAL").strip().upper()
    stage1_bias_mode = stage1_bias_raw if stage1_bias_raw in {"DUAL", "STRICT"} else "DUAL"

    sl_order_type = get_str("BROKER_SL_ORDER_TYPE", "SL").strip().upper()
    if sl_order_type not in {"SL", "SL-M"}:
        sl_order_type = "SL"

    lots_by_underlying = {"NIFTY": 4, "SENSEX": 6, "BANKNIFTY": 6}
    lots_override_raw = merged.get("LOTS_BY_UNDERLYING", "").strip()
    if lots_override_raw:
        try:
            parsed_lots = json.loads(lots_override_raw)
            for sym, val in parsed_lots.items():
                lots_by_underlying[str(sym).strip().upper()] = max(1, int(val))
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    spot_ranges = {"NIFTY": 200.0, "SENSEX": 1200.0, "BANKNIFTY": 1100.0}
    ranges_override_raw = merged.get("SPOT_STRIKE_RANGE_BY_UNDERLYING", "").strip()
    if ranges_override_raw:
        try:
            parsed_ranges = json.loads(ranges_override_raw)
            for sym, val in parsed_ranges.items():
                spot_ranges[str(sym).strip().upper()] = max(0.0, float(val))
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    entry_mode_raw = get_str("ENTRY_MODE", "MOMENTUM_SPIKE").strip().upper()
    entry_mode = entry_mode_raw if entry_mode_raw in {"MOMENTUM_SPIKE", "STAGE2_MA"} else "MOMENTUM_SPIKE"
    exit_mode_raw = get_str("EXIT_MODE", "INR_PROFIT_STAIRCASE").strip().upper()
    exit_mode = (
        exit_mode_raw
        if exit_mode_raw in {"INR_PROFIT_STAIRCASE", "CHANDELIER"}
        else "INR_PROFIT_STAIRCASE"
    )

    risk = RiskConfig(
        lots_per_trade=max(1, get_int("LOTS_PER_TRADE", 4)),
        lots_by_underlying=lots_by_underlying,
        min_margin_buffer_inr=max(0.0, get_float("MIN_MARGIN_BUFFER_INR", 1_000.0)),
        max_daily_loss_inr=get_float("MAX_DAILY_LOSS_INR", 5_000.0),
        max_open_positions=max(1, get_int("MAX_OPEN_POSITIONS", 3)),
        max_trades_per_day=get_int("MAX_TRADES_PER_DAY", 60),
        cooldown_after_sl_seconds=get_int("COOLDOWN_AFTER_SL_SECONDS", 300),
    )

    strategy = StrategyConfig(
        entry_mode=entry_mode,
        exit_mode=exit_mode,
        expiry_filter_enabled=_parse_bool(merged.get("EXPIRY_FILTER_ENABLED"), True),
        spot_strike_range_by_underlying=spot_ranges,
        spike_window_seconds=max(10, get_int("SPIKE_WINDOW_SECONDS", 60)),
        spike_base_min_price=get_float("SPIKE_BASE_MIN_PRICE", 20.0),
        spike_base_max_price=get_float("SPIKE_BASE_MAX_PRICE", 80.0),
        spike_tier1_max_price=get_float("SPIKE_TIER1_MAX_PRICE", 30.0),
        spike_tier1_pct=get_float("SPIKE_TIER1_PCT", 50.0),
        spike_tier2_max_price=get_float("SPIKE_TIER2_MAX_PRICE", 50.0),
        spike_tier2_pct=get_float("SPIKE_TIER2_PCT", 40.0),
        spike_tier3_max_price=get_float("SPIKE_TIER3_MAX_PRICE", 80.0),
        spike_tier3_pct=get_float("SPIKE_TIER3_PCT", 30.0),
        require_entry_above_ema10=_parse_bool(merged.get("REQUIRE_ENTRY_ABOVE_EMA10"), True),
        profit_breakeven_inr=get_float("PROFIT_BREAKEVEN_INR", 1_500.0),
        profit_trail_start_inr=get_float("PROFIT_TRAIL_START_INR", 2_500.0),
        profit_trail_step_inr=max(100.0, get_float("PROFIT_TRAIL_STEP_INR", 2_000.0)),
        profit_trail_lock_inr=get_float("PROFIT_TRAIL_LOCK_INR", 500.0),
        profit_ema20_switch_inr=get_float("PROFIT_EMA20_SWITCH_INR", 5_000.0),
        candidate_strike_offsets=candidate_offsets,
        strike_offset_steps=get_int("STRIKE_OFFSET_STEPS", 0),
        chain_strikes_each_side=get_int("CHAIN_STRIKES_EACH_SIDE", 13),
        min_option_oi=get_int("MIN_OPTION_OI", 50_000),
        min_option_volume=get_int("MIN_OPTION_VOLUME", 5_000),
        max_bid_ask_spread_pct=get_float("MAX_BID_ASK_SPREAD_PCT", 2.5),
        min_option_premium=get_float("MIN_OPTION_PREMIUM", 20.0),
        max_option_premium=get_float("MAX_OPTION_PREMIUM", 400.0),
        stop_loss_pct=get_float("STOP_LOSS_PCT", 12.0),
        max_stop_loss_pts=max(0.0, get_float("MAX_STOP_LOSS_PTS", 20.0)),
        breakeven_trigger_pct=get_float("BREAKEVEN_TRIGGER_PCT", 4.0),
        breakeven_max_trigger_pts=max(0.0, get_float("BREAKEVEN_MAX_TRIGGER_PTS", 8.0)),
        breakeven_slippage_buffer_pts=max(0.0, get_float("BREAKEVEN_SLIPPAGE_BUFFER_PTS", 1.0)),
        trailing_trigger_pct=get_float("TRAILING_TRIGGER_PCT", 12.0),
        trailing_max_trigger_pts=max(0.0, get_float("TRAILING_MAX_TRIGGER_PTS", 15.0)),
        trailing_sl_offset_pct=get_float("TRAILING_SL_OFFSET_PCT", 10.0),
        breakeven_buffer_pct=get_float("BREAKEVEN_BUFFER_PCT", 2.0),
        chandelier_atr_period=max(2, get_int("CHANDELIER_ATR_PERIOD", 14)),
        chandelier_lookback=max(2, get_int("CHANDELIER_LOOKBACK", 14)),
        chandelier_mult_base=get_float("CHANDELIER_MULT_BASE", 2.0),
        chandelier_tighten_pct=get_float("CHANDELIER_TIGHTEN_PCT", 30.0),
        chandelier_tighten_max_pts=max(0.0, get_float("CHANDELIER_TIGHTEN_MAX_PTS", 40.0)),
        chandelier_mult_tight=get_float("CHANDELIER_MULT_TIGHT", 1.2),
        partial_tp_trigger_pct=get_float("PARTIAL_TP_TRIGGER_PCT", 50.0),
        partial_tp_book_pct=get_float("PARTIAL_TP_BOOK_PCT", 50.0),
        partial_tp2_trigger_pct=get_float("PARTIAL_TP2_TRIGGER_PCT", 80.0),
        partial_tp2_book_pct=get_float("PARTIAL_TP2_BOOK_PCT", 50.0),
        runner_min_lots=max(1, get_int("RUNNER_MIN_LOTS", 2)),
        runner_trail_timeframe=get_str("RUNNER_TRAIL_TIMEFRAME", "5m").strip().lower() or "5m",
        hard_tp_pct=max(0.0, get_float("HARD_TP_PCT", 0.0)),
        exit_ema10_mode=exit_ema10_mode,
        stage1_bias_mode=stage1_bias_mode,
        ema_fast=get_int("EMA_FAST", 9),
        ema_slow=get_int("EMA_SLOW", 21),
        rsi_period=get_int("RSI_PERIOD", 14),
        rsi_bull_min=get_float("RSI_BULL_MIN", 54.0),
        rsi_bull_max=get_float("RSI_BULL_MAX", 78.0),
        rsi_bear_min=get_float("RSI_BEAR_MIN", 22.0),
        rsi_bear_max=get_float("RSI_BEAR_MAX", 46.0),
        pcr_bull_min=get_float("PCR_BULL_MIN", 1.05),
        pcr_bear_max=get_float("PCR_BEAR_MAX", 0.95),
        min_confidence=get_float("MIN_CONFIDENCE", 0.55),
        option_volume_surge_multiplier=get_float(
            "OPTION_VOLUME_SURGE_MULTIPLIER",
            get_float("VOLUME_SURGE_MULTIPLIER", 1.2),
        ),
        futures_volume_surge_multiplier=get_float("FUTURES_VOLUME_SURGE_MULTIPLIER", 1.0),
        volume_avg_period=get_int("VOLUME_AVG_PERIOD", 20),
        crossover_lookback_bars=max(1, get_int("CROSSOVER_LOOKBACK_BARS", 6)),
        ma_below_lookback_bars=max(1, get_int("MA_BELOW_LOOKBACK_BARS", 15)),
        ma_below_min_bars=max(1, get_int("MA_BELOW_MIN_BARS", 12)),
        ma_below_min_count=max(1, min(4, get_int("MA_BELOW_MIN_COUNT", 3))),
    )

    ob_mode_raw = get_str("OB_MODE", "SHADOW").strip().upper()
    ob_mode = ob_mode_raw if ob_mode_raw in {"OFF", "SHADOW", "FILTER_ONLY", "CONFLUENCE"} else "SHADOW"
    ob_fail_raw = get_str("OB_FAIL_MODE", "OPEN").strip().upper()
    ob_fail_mode = ob_fail_raw if ob_fail_raw in {"OPEN", "CLOSED"} else "OPEN"

    volumetric_ob = VolumetricOBConfig(
        enabled=_parse_bool(merged.get("ENABLE_VOLUMETRIC_OB"), True),
        mode=ob_mode,
        buffer_pts=get_float("OB_BUFFER_PTS", 15.0),
        atr_period=max(2, get_int("OB_ATR_PERIOD", 14)),
        atr_mult=get_float("OB_ATR_MULT", 1.4),
        vol_sma_period=max(2, get_int("OB_VOL_SMA_PERIOD", 20)),
        vol_mult=get_float("OB_VOL_MULT", 1.5),
        swing_lookback=max(1, get_int("OB_SWING_LOOKBACK", 4)),
        max_impulse_candles=max(1, min(3, get_int("OB_MAX_IMPULSE_CANDLES", 3))),
        use_full_wick=_parse_bool(merged.get("OB_USE_FULL_WICK"), False),
        lookback_days=max(1, get_int("OB_LOOKBACK_DAYS", 5)),
        max_age_sessions=max(1, get_int("OB_MAX_AGE_SESSIONS", 4)),
        max_zones_per_side=max(1, get_int("OB_MAX_ZONES_PER_SIDE", 3)),
        stale_timeout_sec=max(60, get_int("OB_STALE_TIMEOUT_SEC", 420)),
        fail_mode=ob_fail_mode,
        rollover_on_expiry=_parse_bool(merged.get("OB_ROLLOVER_ON_EXPIRY"), True),
        rollover_time_ist=_parse_time(get_str("OB_ROLLOVER_TIME_IST", "14:00"), time(14, 0)),
        rollover_by_volume=_parse_bool(merged.get("OB_ROLLOVER_BY_VOLUME"), True),
        confluence_boost=get_float("OB_CONFLUENCE_BOOST", 0.12),
        state_dir=get_str("OB_STATE_DIR", "data/ob_state"),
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
        poll_interval_seconds=get_int("POLL_INTERVAL_SECONDS", 5),
        market_open_time=_parse_time(get_str("MARKET_OPEN_TIME", "09:15"), time(9, 15)),
        no_new_entry_after=_parse_time(get_str("NO_NEW_ENTRY_AFTER", "15:30"), time(15, 30)),
        expiry_day_no_new_entry_after=_parse_time(
            get_str("EXPIRY_DAY_NO_NEW_ENTRY_AFTER", "14:30"), time(14, 30)
        ),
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
        enable_websocket=_parse_bool(merged.get("ENABLE_WEBSOCKET"), True),
        telegram_bot_token=get_str("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=get_str("TELEGRAM_CHAT_ID", ""),
        db_path=get_str("DB_PATH", "data/zerodha_bot.sqlite"),
        instruments_cache_dir=get_str("INSTRUMENTS_CACHE_DIR", "data/cache"),
        log_level=get_str("LOG_LEVEL", "INFO").upper(),
        risk=risk,
        strategy=strategy,
        volumetric_ob=volumetric_ob,
    )
