"""Offline unit & integration tests for the Zerodha-only Volumetric Order Block engine."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List

from zerodha_bot.bot import TradingBot
from zerodha_bot.candle_aggregator import Candle5mAggregator
from zerodha_bot.config import (
    DEFAULT_UNDERLYINGS,
    BotConfig,
    StrategyConfig,
    VolumetricOBConfig,
    load_config,
)
from zerodha_bot.kite_adapter import KiteConnectClient
from zerodha_bot.models import (
    Bar5m,
    FuturesContract,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    Position,
    SignalDirection,
)
from zerodha_bot.strategy import OptionBuyingStrategy
from zerodha_bot.volumetric_order_blocks import (
    IST,
    NIFTY_SPOT_TOKEN,
    OBDirection,
    OBState,
    VolumetricOrderBlockEngine,
    align_spot_and_futures_5m,
    select_active_futures_row,
)


class _SyntheticDataFrame:
    """Minimal DataFrame-compatible wrapper exposing `.to_dict('records')` without pandas."""

    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def to_dict(self, orient: str = "records") -> List[Dict[str, Any]]:
        assert orient == "records"
        return list(self._rows)


def _make_baseline_rows(
    count: int = 24,
    start_ist: datetime = datetime(2026, 12, 10, 9, 15, tzinfo=IST),
    base_spot: float = 24400.0,
    basis: float = 30.0,
    vol: int = 10_000,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    spot_rows: List[Dict[str, Any]] = []
    fut_rows: List[Dict[str, Any]] = []
    for i in range(count):
        ts = start_ist + timedelta(minutes=5 * i)
        # Small alternating 4-pt candles so ATR(14) ~ 6-7 pts
        o = base_spot + (1.0 if i % 2 == 0 else -1.0)
        c = o + (2.0 if i % 2 == 0 else -2.0)
        h = max(o, c) + 2.0
        l = min(o, c) - 2.0
        spot_rows.append({"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": 0})
        fut_rows.append(
            {
                "timestamp": ts,
                "open": o + basis,
                "high": h + basis,
                "low": l + basis,
                "close": c + basis,
                "volume": vol,
            }
        )
    return spot_rows, fut_rows


def test_bearish_and_bullish_ob_detection_exact_bounds_and_signed_vol_delta(tmp_path: Path) -> None:
    spot_rows, fut_rows = _make_baseline_rows(count=22, base_spot=24400.0, basis=25.0, vol=10_000)

    # Bar 22 (11:05): Green origin candle before bearish impulse
    ts_origin_bear = spot_rows[-1]["timestamp"] + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts_origin_bear, "open": 24400.0, "high": 24412.0, "low": 24398.0, "close": 24408.0, "volume": 0})
    fut_rows.append({"timestamp": ts_origin_bear, "open": 24425.0, "high": 24437.0, "low": 24423.0, "close": 24433.0, "volume": 8_000})

    # Bar 23 (11:10): Strong bearish impulse (body=28 > 1.4*ATR, closes below prior swing low ~24397)
    # Signed delta = +8,000 - 30,000 = -22,000 (< 0 and abs >= 1.5 * 10,000)
    ts_imp_bear = ts_origin_bear + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts_imp_bear, "open": 24408.0, "high": 24410.0, "low": 24378.0, "close": 24380.0, "volume": 0})
    fut_rows.append({"timestamp": ts_imp_bear, "open": 24433.0, "high": 24435.0, "low": 24403.0, "close": 24405.0, "volume": 30_000})

    # Bar 24 (11:15): Red origin candle before bullish impulse
    ts_origin_bull = ts_imp_bear + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts_origin_bull, "open": 24382.0, "high": 24384.0, "low": 24370.0, "close": 24374.0, "volume": 0})
    fut_rows.append({"timestamp": ts_origin_bull, "open": 24407.0, "high": 24409.0, "low": 24395.0, "close": 24399.0, "volume": 9_000})

    # Bar 25 (11:20): Strong bullish impulse (body=42 > 1.4*ATR, closes above prior swing high ~24412)
    # Signed delta = -9,000 + 36,000 = +27,000 (> 0 and abs >= 1.5 * ~11,000)
    ts_imp_bull = ts_origin_bull + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts_imp_bull, "open": 24374.0, "high": 24418.0, "low": 24372.0, "close": 24416.0, "volume": 0})
    fut_rows.append({"timestamp": ts_imp_bull, "open": 24399.0, "high": 24443.0, "low": 24397.0, "close": 24441.0, "volume": 36_000})

    engine = VolumetricOrderBlockEngine(
        VolumetricOBConfig(use_full_wick=False),
        state_path=tmp_path / "ob_state.json",
    )
    # Notice: Bar 25 closes at 24416 > Bearish OB high 24412, so let's inspect Bearish OB before Bar 25,
    # then inspect Bullish OB after Bar 25!
    zones_at_bear = engine.update(
        _SyntheticDataFrame(spot_rows[:-2]),
        _SyntheticDataFrame(fut_rows[:-2]),
        futures_symbol="NIFTY26DECFUT",
        now_ist=ts_imp_bear + timedelta(minutes=5),
    )
    bearish = [z for z in zones_at_bear if z.direction == OBDirection.BEARISH]
    assert len(bearish) == 1
    assert bearish[0].ob_low == 24400.0  # origin open
    assert bearish[0].ob_high == 24412.0  # origin high
    assert bearish[0].vol_delta == -22_000
    assert bearish[0].vol_ratio >= 1.5

    # Now append bullish impulse bars -> Bearish OB invalidated by close 24416 > 24412; Bullish OB created!
    zones_at_bull = engine.update(
        _SyntheticDataFrame(spot_rows),
        _SyntheticDataFrame(fut_rows),
        futures_symbol="NIFTY26DECFUT",
        now_ist=ts_imp_bull + timedelta(minutes=5),
    )
    bullish = [z for z in zones_at_bull if z.direction == OBDirection.BULLISH]
    assert len(bullish) == 1
    assert bullish[0].ob_low == 24370.0  # origin low
    assert bullish[0].ob_high == 24382.0  # origin open
    assert bullish[0].vol_delta == 27_000
    assert bullish[0].vol_ratio >= 1.5
    assert [z for z in zones_at_bull if z.direction == OBDirection.BEARISH] == []


def test_rejects_low_volume_and_weak_body_candles(tmp_path: Path) -> None:
    spot_rows, fut_rows = _make_baseline_rows(count=22, base_spot=24400.0, basis=20.0, vol=20_000)

    # Case 1: Strong body, but low volume delta (20k - 15k = +5k vs 1.5 * 20k = 30k)
    ts1 = spot_rows[-1]["timestamp"] + timedelta(minutes=5)
    ts2 = ts1 + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts1, "open": 24400.0, "high": 24410.0, "low": 24398.0, "close": 24406.0, "volume": 0})
    fut_rows.append({"timestamp": ts1, "open": 24420.0, "high": 24430.0, "low": 24418.0, "close": 24426.0, "volume": 20_000})
    spot_rows.append({"timestamp": ts2, "open": 24406.0, "high": 24407.0, "low": 24375.0, "close": 24377.0, "volume": 0})
    fut_rows.append({"timestamp": ts2, "open": 24426.0, "high": 24427.0, "low": 24395.0, "close": 24397.0, "volume": 15_000})

    # Case 2: High volume, but weak body (body = 5 pts < 1.4 * ATR ~ 8.4)
    ts3 = ts2 + timedelta(minutes=5)
    ts4 = ts3 + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts3, "open": 24377.0, "high": 24380.0, "low": 24374.0, "close": 24375.0, "volume": 0})
    fut_rows.append({"timestamp": ts3, "open": 24397.0, "high": 24400.0, "low": 24394.0, "close": 24395.0, "volume": 5_000})
    spot_rows.append({"timestamp": ts4, "open": 24375.0, "high": 24383.0, "low": 24374.0, "close": 24380.0, "volume": 0})
    fut_rows.append({"timestamp": ts4, "open": 24395.0, "high": 24403.0, "low": 24394.0, "close": 24400.0, "volume": 60_000})

    engine = VolumetricOrderBlockEngine(VolumetricOBConfig(), state_path=tmp_path / "reject.json")
    zones = engine.update(spot_rows, fut_rows, now_ist=ts4 + timedelta(minutes=5))
    assert zones == []


def test_lifecycle_wick_test_invalidation_and_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "persist_ob.json"
    spot_rows, fut_rows = _make_baseline_rows(count=22, base_spot=24500.0, basis=20.0, vol=10_000)

    # Bearish OB origin [24500, 24512]
    ts1 = spot_rows[-1]["timestamp"] + timedelta(minutes=5)
    ts2 = ts1 + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts1, "open": 24500.0, "high": 24512.0, "low": 24498.0, "close": 24508.0, "volume": 0})
    fut_rows.append({"timestamp": ts1, "open": 24520.0, "high": 24532.0, "low": 24518.0, "close": 24528.0, "volume": 8_000})
    spot_rows.append({"timestamp": ts2, "open": 24508.0, "high": 24510.0, "low": 24472.0, "close": 24475.0, "volume": 0})
    fut_rows.append({"timestamp": ts2, "open": 24528.0, "high": 24530.0, "low": 24492.0, "close": 24495.0, "volume": 32_000})

    engine = VolumetricOrderBlockEngine(VolumetricOBConfig(), state_path=state_file)
    zones = engine.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=ts2 + timedelta(minutes=5))
    assert len(zones) == 1
    assert zones[0].state == OBState.ACTIVE
    assert zones[0].touch_count == 0

    # Wick enters zone (high=24506 >= 24500) and rejects (close=24494 <= 24512) -> TESTED, touch_count=1
    ts3 = ts2 + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts3, "open": 24476.0, "high": 24506.0, "low": 24475.0, "close": 24494.0, "volume": 0})
    fut_rows.append({"timestamp": ts3, "open": 24496.0, "high": 24526.0, "low": 24495.0, "close": 24514.0, "volume": 12_000})
    zones = engine.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=ts3 + timedelta(minutes=5))
    assert zones[0].state == OBState.TESTED
    assert zones[0].touch_count == 1

    # Re-evaluating same closed bars does NOT double-increment touch_count, and reload from JSON preserves state
    reloaded = VolumetricOrderBlockEngine(VolumetricOBConfig(), state_path=state_file)
    assert len(reloaded.active_zones) == 1
    assert reloaded.active_zones[0].touch_count == 1
    reloaded.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=ts3 + timedelta(minutes=7))
    assert reloaded.active_zones[0].touch_count == 1

    # Decisive 5m close strictly above ob_high (24515 > 24512) -> INVALIDATED & pruned
    ts4 = ts3 + timedelta(minutes=5)
    spot_rows.append({"timestamp": ts4, "open": 24494.0, "high": 24518.0, "low": 24493.0, "close": 24515.0, "volume": 0})
    fut_rows.append({"timestamp": ts4, "open": 24514.0, "high": 24538.0, "low": 24513.0, "close": 24535.0, "volume": 18_000})
    zones_after_break = reloaded.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=ts4 + timedelta(minutes=5))
    assert zones_after_break == []


def test_non_repainting_drops_unclosed_forming_candle(tmp_path: Path) -> None:
    spot_rows, fut_rows = _make_baseline_rows(count=22, base_spot=24400.0, basis=20.0, vol=10_000)
    ts1 = spot_rows[-1]["timestamp"] + timedelta(minutes=5)
    ts2 = ts1 + timedelta(minutes=5)  # 11:10 bar (covers 11:10..11:15)

    spot_rows.append({"timestamp": ts1, "open": 24400.0, "high": 24412.0, "low": 24398.0, "close": 24408.0, "volume": 0})
    fut_rows.append({"timestamp": ts1, "open": 24420.0, "high": 24432.0, "low": 24418.0, "close": 24428.0, "volume": 8_000})
    spot_rows.append({"timestamp": ts2, "open": 24408.0, "high": 24410.0, "low": 24375.0, "close": 24378.0, "volume": 0})
    fut_rows.append({"timestamp": ts2, "open": 24428.0, "high": 24430.0, "low": 24395.0, "close": 24398.0, "volume": 35_000})

    engine = VolumetricOrderBlockEngine(VolumetricOBConfig(), state_path=tmp_path / "nr.json")
    # At ts2 + 3m (11:13 IST), ts2 (11:10..11:15) is still forming -> MUST be dropped!
    zones_forming = engine.update(spot_rows, fut_rows, now_ist=ts2 + timedelta(minutes=3))
    assert zones_forming == []

    # At ts2 + 5m + 2s (11:15:02 IST), ts2 is closed -> zone is confirmed!
    zones_closed = engine.update(spot_rows, fut_rows, now_ist=ts2 + timedelta(minutes=5, seconds=2))
    assert len(zones_closed) == 1


def test_basis_mapping_missing_timestamps_and_expiry_rollover() -> None:
    t0 = datetime(2026, 12, 10, 9, 15, tzinfo=IST)
    spot = [
        Bar5m(t0, 24400.0, 24410.0, 24395.0, 24405.0, volume=0),
        Bar5m(t0 + timedelta(minutes=5), 24405.0, 24420.0, 24402.0, 24415.0, volume=0),
        Bar5m(t0 + timedelta(minutes=10), 24415.0, 24425.0, 24410.0, 24420.0, volume=0),
    ]
    # Missing middle bar in futures, and +40 basis on bar 0, +35 basis on bar 2
    fut = [
        Bar5m(t0, 24440.0, 24455.0, 24435.0, 24445.0, volume=50_000),
        Bar5m(t0 + timedelta(minutes=10), 24450.0, 24462.0, 24445.0, 24455.0, volume=65_000),
    ]
    aligned, latest_basis = align_spot_and_futures_5m(spot, fut)
    assert len(aligned) == 2
    assert latest_basis == 35.0
    assert aligned[0].close == 24405.0  # Spot-equivalent
    assert aligned[0].open == 24400.0
    assert aligned[0].high == 24415.0
    assert aligned[0].volume == 50_000  # Futures volume preserved

    # Expiry-day rollover tests
    instruments = [
        {"name": "NIFTY", "instrument_type": "FUT", "tradingsymbol": "NIFTY26DECFUT", "expiry": date(2026, 12, 31)},
        {"name": "NIFTY", "instrument_type": "FUT", "tradingsymbol": "NIFTY27JANFUT", "expiry": date(2027, 1, 28)},
    ]
    # Before cutoff with lower next-month volume -> keep front month
    sel1 = select_active_futures_row(
        instruments,
        now_ist=datetime(2026, 12, 31, 11, 0, tzinfo=IST),
        rollover_cutoff=time(14, 0),
        volume_by_symbol={"NIFTY26DECFUT": 500_000, "NIFTY27JANFUT": 300_000},
    )
    assert sel1["tradingsymbol"] == "NIFTY26DECFUT"

    # Before cutoff when next-month volume > front-month volume -> roll over
    sel2 = select_active_futures_row(
        instruments,
        now_ist=datetime(2026, 12, 31, 11, 0, tzinfo=IST),
        rollover_cutoff=time(14, 0),
        volume_by_symbol={"NIFTY26DECFUT": 400_000, "NIFTY27JANFUT": 600_000},
    )
    assert sel2["tradingsymbol"] == "NIFTY27JANFUT"

    # After cutoff on expiry day -> roll over even without volume map
    sel3 = select_active_futures_row(
        instruments,
        now_ist=datetime(2026, 12, 31, 14, 5, tzinfo=IST),
        rollover_cutoff=time(14, 0),
    )
    assert sel3["tradingsymbol"] == "NIFTY27JANFUT"


def test_gating_modes_stale_fail_open_and_exit_safety(tmp_path: Path) -> None:
    spot_rows, fut_rows = _make_baseline_rows(count=22, base_spot=24500.0, basis=20.0, vol=10_000)
    ts1 = spot_rows[-1]["timestamp"] + timedelta(minutes=5)
    ts2 = ts1 + timedelta(minutes=5)
    # Bearish Supply OB [24500, 24512]
    spot_rows.append({"timestamp": ts1, "open": 24500.0, "high": 24512.0, "low": 24498.0, "close": 24508.0, "volume": 0})
    fut_rows.append({"timestamp": ts1, "open": 24520.0, "high": 24532.0, "low": 24518.0, "close": 24528.0, "volume": 8_000})
    spot_rows.append({"timestamp": ts2, "open": 24508.0, "high": 24510.0, "low": 24472.0, "close": 24475.0, "volume": 0})
    fut_rows.append({"timestamp": ts2, "open": 24528.0, "high": 24530.0, "low": 24492.0, "close": 24495.0, "volume": 32_000})

    now_fresh = ts2 + timedelta(minutes=5)
    # Spot=24490 is 10 pts below Supply OB (24500) -> within 15 pt OB_BUFFER_PTS!
    spot_near_supply = 24490.0

    # 1. SHADOW mode logs would_block=True, but allows entry and keeps base confidence
    eng_shadow = VolumetricOrderBlockEngine(VolumetricOBConfig(mode="SHADOW"), state_path=tmp_path / "s.json")
    eng_shadow.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=now_fresh)
    ctx_shadow = eng_shadow.get_context(spot_near_supply, now_ist=now_fresh)
    assert ctx_shadow["near_supply_buffer"] is True
    allowed, conf, _, meta = eng_shadow.evaluate_entry_gate(SignalDirection.BULLISH_CE, ctx_shadow, 0.70)
    assert allowed is True
    assert conf == 0.70
    assert meta["would_block"] is True

    # 2. FILTER_ONLY blocks BULLISH_CE near Bearish Supply OB, allows BEARISH_PE without boost
    eng_filter = VolumetricOrderBlockEngine(VolumetricOBConfig(mode="FILTER_ONLY"), state_path=tmp_path / "f.json")
    eng_filter.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=now_fresh)
    ctx_filter = eng_filter.get_context(spot_near_supply, now_ist=now_fresh)
    allowed_ce, _, reason_ce, _ = eng_filter.evaluate_entry_gate(SignalDirection.BULLISH_CE, ctx_filter, 0.70)
    assert allowed_ce is False
    assert "BlockedBySupplyOB" in reason_ce
    allowed_pe, conf_pe, _, _ = eng_filter.evaluate_entry_gate(SignalDirection.BEARISH_PE, ctx_filter, 0.70)
    assert allowed_pe is True
    assert conf_pe == 0.70

    # 3. CONFLUENCE blocks CE near Supply OB AND boosts PE rejecting at fresh Supply OB
    eng_conf = VolumetricOrderBlockEngine(VolumetricOBConfig(mode="CONFLUENCE"), state_path=tmp_path / "c.json")
    eng_conf.update(spot_rows, fut_rows, futures_symbol="NIFTY26DECFUT", now_ist=now_fresh)
    ctx_conf = eng_conf.get_context(spot_near_supply, now_ist=now_fresh)
    allowed_ce2, _, _, _ = eng_conf.evaluate_entry_gate(SignalDirection.BULLISH_CE, ctx_conf, 0.70)
    assert allowed_ce2 is False
    allowed_pe2, conf_pe2, reason_pe2, _ = eng_conf.evaluate_entry_gate(SignalDirection.BEARISH_PE, ctx_conf, 0.70)
    assert allowed_pe2 is True
    assert conf_pe2 > 0.70
    assert "SupplyOBConfluence" in reason_pe2

    # 4. Stale data (> 420s) fails OPEN by default
    now_stale = ts2 + timedelta(seconds=500)
    ctx_stale = eng_filter.get_context(spot_near_supply, now_ist=now_stale)
    assert ctx_stale["data_stale"] is True
    allowed_stale, _, reason_stale, _ = eng_filter.evaluate_entry_gate(SignalDirection.BULLISH_CE, ctx_stale, 0.70)
    assert allowed_stale is True
    assert reason_stale == "OBStaleFailOpen"

    # 5. Exits / Stop-Losses are NEVER blocked and CONFLUENCE gives partial-book advice on 3-lot profitable CE at Supply OB
    pos = Position(
        position_id="P1",
        underlying="NIFTY",
        tradingsymbol="NIFTY26DEC24500CE",
        exchange="NFO",
        expiry=date(2026, 12, 31),
        strike=24500.0,
        option_type=OptionType.CE,
        quantity=195,  # 3 lots * 65
        lot_size=65,
        entry_price=100.0,
        current_price=125.0,
        stop_loss=80.0,
        target=145.0,
        highest_price=125.0,
        trailing_active=False,
        opened_at=datetime(2026, 12, 10, 10, 0),
        entry_order_id="O1",
    )
    strat = OptionBuyingStrategy(StrategyConfig(stop_loss_pct=20.0))
    advice = strat.evaluate_ob_position_management(pos, eng_conf, ctx_conf, is_overnight_check=True)
    assert advice["should_partial_book"] is True
    assert advice["tighten_trailing_sl"] is True
    assert advice["overnight_hold_warning"] is True
    assert pos.stop_loss > 80.0  # tightened upward only

    # Stop-loss check triggers immediately regardless of OB state
    assert strat.check_exit(pos, 75.0, []) in {"STOP_LOSS", "TRAILING_SL"}


def test_candle_5m_aggregator_and_config_defaults(tmp_path: Path) -> None:
    agg5 = Candle5mAggregator()
    tok = 99999
    assert agg5.on_quote(tok, 24400.0, 10_000, 100, datetime(2026, 12, 10, 10, 0, 10)) is None
    assert agg5.on_quote(tok, 24415.0, 18_500, 110, datetime(2026, 12, 10, 10, 4, 50)) is None
    closed = agg5.on_quote(tok, 24412.0, 20_000, 115, datetime(2026, 12, 10, 10, 5, 2))
    assert closed is not None
    assert closed.timestamp == datetime(2026, 12, 10, 10, 0, tzinfo=IST)
    assert closed.volume == 8_500
    assert closed.high == 24415.0

    # Default config loads OB_MODE=SHADOW and ENABLE_VOLUMETRIC_OB=True
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    cfg = load_config(env_file)
    assert cfg.volumetric_ob.enabled is True
    assert cfg.volumetric_ob.mode == "SHADOW"
    assert cfg.volumetric_ob.buffer_pts == 15.0
    assert cfg.volumetric_ob.atr_mult == 1.4
    assert cfg.volumetric_ob.vol_mult == 1.5
    assert cfg.volumetric_ob.stale_timeout_sec == 420
    assert cfg.volumetric_ob.fail_mode == "OPEN"


def test_kite_client_5m_rate_limit_and_bot_stale_fail_open(tmp_path: Path, caplog: Any) -> None:
    import time as time_mod

    class _MockKite:
        def __init__(self) -> None:
            self.hist_calls: List[tuple[int, float]] = []

        def margins(self) -> Dict[str, Any]:
            return {"equity": {"available": {"live_balance": 200_000.0}}}

        def instruments(self, exchange: str) -> List[Dict[str, Any]]:
            return [
                {
                    "instrument_token": 9001,
                    "tradingsymbol": "NIFTY26DECFUT",
                    "name": "NIFTY",
                    "expiry": date.today() + timedelta(days=10),
                    "strike": 0.0,
                    "lot_size": 65,
                    "instrument_type": "FUT",
                }
            ]

        def historical_data(self, token: int, from_dt: Any, to_dt: Any, interval: str, oi: bool = False) -> List[Dict[str, Any]]:
            self.hist_calls.append((token, time_mod.monotonic()))
            if token == NIFTY_SPOT_TOKEN and interval == "5minute":
                raise RuntimeError("Simulated Kite 5m API timeout")
            return []

    mock_kite = _MockKite()
    client = KiteConnectClient(
        api_key="k",
        access_token="t",
        cache_dir=str(tmp_path / "cache"),
        kite_instance=mock_kite,
        hist_min_interval_sec=0.35,
        retry_attempts=1,
    )
    assert client.get_spot_instrument_token("NSE:NIFTY 50") == NIFTY_SPOT_TOKEN

    # Calling get_5m_bars when Kite throws returns [] safely without crashing
    bars = client.get_5m_bars(NIFTY_SPOT_TOKEN, "NSE", "NSE:NIFTY 50", now_ist=datetime(2026, 12, 10, 10, 5, 5, tzinfo=IST))
    assert bars == []

    # Back-to-back historical calls stay safely below Zerodha ~3 req/s rate limit (>= 0.35s apart)
    client.get_5m_bars(9001, "NFO", "NIFTY26DECFUT", now_ist=datetime(2026, 12, 10, 10, 5, 5, tzinfo=IST))
    assert len(mock_kite.hist_calls) == 2
    elapsed = mock_kite.hist_calls[1][1] - mock_kite.hist_calls[0][1]
    assert elapsed >= 0.33

    # TradingBot in SHADOW mode with SimulatedMarketFeed runs cleanly and emits structured OB_DECISION logs
    cfg = BotConfig(
        underlyings=["NIFTY"],
        respect_market_hours=True,
        db_path=str(tmp_path / "bot.sqlite"),
        strategy=StrategyConfig(
            entry_mode="STAGE2_MA",
            expiry_filter_enabled=False,
            rsi_bull_max=95.0,
            pcr_bull_min=0.5,
            min_confidence=0.45,
            option_volume_surge_multiplier=1.2,
            futures_volume_surge_multiplier=1.0,
            crossover_lookback_bars=30,
        ),
        volumetric_ob=VolumetricOBConfig(
            enabled=True,
            mode="SHADOW",
            state_dir=str(tmp_path / "ob_state"),
        ),
    )
    from zerodha_bot.kite_adapter import SimulatedMarketFeed

    feed = SimulatedMarketFeed(capital_inr=100_000.0, seed=12, bias_by_underlying={"NIFTY": 0.0012})
    bot = TradingBot(cfg, broker=feed)
    try:
        with caplog.at_level(logging.INFO):
            report = bot.run_cycle(override_now=datetime(2026, 12, 1, 10, 30))
        assert report.underlyings_scanned == 1
        assert any("OB_DECISION" in rec.message for rec in caplog.records)
    finally:
        bot.close()
