"""Zerodha-only Volumetric Order Block (Supply & Demand) engine for Nifty options trading."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .config import VolumetricOBConfig
from .models import Bar5m, Position, SignalDirection

IST = ZoneInfo("Asia/Kolkata")
NIFTY_SPOT_TOKEN = 256265


class OBDirection(str, Enum):
    BEARISH = "BEARISH"  # Supply zone
    BULLISH = "BULLISH"  # Demand zone


class OBState(str, Enum):
    ACTIVE = "ACTIVE"
    TESTED = "TESTED"
    INVALIDATED = "INVALIDATED"


@dataclass(frozen=True)
class AlignedBar5m:
    """5-minute Spot-equivalent OHLC bar paired with Futures volume and basis."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    spot_close: float
    fut_close: float
    basis: float


@dataclass
class VolumetricOrderBlock:
    """Deterministic Supply (Bearish) or Demand (Bullish) Volumetric Order Block."""

    zone_id: str
    direction: OBDirection
    ob_low: float
    ob_high: float
    origin_ts: datetime
    formed_at: datetime
    vol_delta: int
    vol_ratio: float
    atr_value: float
    impulse_body: float
    state: OBState = OBState.ACTIVE
    touch_count: int = 0
    last_evaluated_ts: Optional[datetime] = None
    last_touched_ts: Optional[datetime] = None
    basis_at_formation: float = 0.0
    futures_symbol: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "direction": self.direction.value,
            "ob_low": round(self.ob_low, 2),
            "ob_high": round(self.ob_high, 2),
            "origin_ts": to_ist(self.origin_ts).isoformat(),
            "formed_at": to_ist(self.formed_at).isoformat(),
            "vol_delta": int(self.vol_delta),
            "vol_ratio": round(self.vol_ratio, 4),
            "atr_value": round(self.atr_value, 2),
            "impulse_body": round(self.impulse_body, 2),
            "state": self.state.value,
            "touch_count": int(self.touch_count),
            "last_evaluated_ts": (
                to_ist(self.last_evaluated_ts).isoformat()
                if self.last_evaluated_ts is not None
                else None
            ),
            "last_touched_ts": (
                to_ist(self.last_touched_ts).isoformat()
                if self.last_touched_ts is not None
                else None
            ),
            "basis_at_formation": round(self.basis_at_formation, 2),
            "futures_symbol": self.futures_symbol,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "VolumetricOrderBlock":
        last_eval_raw = raw.get("last_evaluated_ts")
        last_touch_raw = raw.get("last_touched_ts")
        return cls(
            zone_id=str(raw["zone_id"]),
            direction=OBDirection(str(raw["direction"])),
            ob_low=float(raw["ob_low"]),
            ob_high=float(raw["ob_high"]),
            origin_ts=to_ist(datetime.fromisoformat(str(raw["origin_ts"]))),
            formed_at=to_ist(datetime.fromisoformat(str(raw["formed_at"]))),
            vol_delta=int(raw["vol_delta"]),
            vol_ratio=float(raw["vol_ratio"]),
            atr_value=float(raw["atr_value"]),
            impulse_body=float(raw["impulse_body"]),
            state=OBState(str(raw.get("state", "ACTIVE"))),
            touch_count=int(raw.get("touch_count", 0)),
            last_evaluated_ts=(
                to_ist(datetime.fromisoformat(str(last_eval_raw)))
                if last_eval_raw
                else None
            ),
            last_touched_ts=(
                to_ist(datetime.fromisoformat(str(last_touch_raw)))
                if last_touch_raw
                else None
            ),
            basis_at_formation=float(raw.get("basis_at_formation", 0.0)),
            futures_symbol=str(raw.get("futures_symbol", "")),
        )


def to_ist(dt: datetime) -> datetime:
    """Normalize a naive or timezone-aware datetime to Asia/Kolkata."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def floor_5m(dt: datetime) -> datetime:
    """Floor an IST datetime to its 5-minute candle start."""
    ist_dt = to_ist(dt)
    return ist_dt.replace(minute=ist_dt.minute - (ist_dt.minute % 5), second=0, microsecond=0)


def _parse_timestamp(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return to_ist(raw)
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return to_ist(datetime.fromisoformat(text))


def normalize_ohlcv_bars(data: Any) -> List[Bar5m]:
    """Convert Bar5m sequence, dict records, or a DataFrame-like object into Bar5m list."""
    if data is None:
        return []
    if hasattr(data, "to_dict") and callable(data.to_dict):
        records = data.to_dict("records")
    else:
        records = list(data)

    out: List[Bar5m] = []
    for item in records:
        if isinstance(item, Bar5m):
            out.append(
                Bar5m(
                    timestamp=to_ist(item.timestamp).replace(second=0, microsecond=0),
                    open=float(item.open),
                    high=float(item.high),
                    low=float(item.low),
                    close=float(item.close),
                    volume=int(item.volume),
                    oi=int(item.oi),
                )
            )
        elif isinstance(item, Mapping):
            ts_raw = item.get("timestamp") or item.get("date")
            if ts_raw is None:
                continue
            out.append(
                Bar5m(
                    timestamp=_parse_timestamp(ts_raw).replace(second=0, microsecond=0),
                    open=float(item["open"]),
                    high=float(item["high"]),
                    low=float(item["low"]),
                    close=float(item["close"]),
                    volume=int(float(item.get("volume") or 0)),
                    oi=int(float(item.get("oi") or 0)),
                )
            )
    out.sort(key=lambda b: b.timestamp)
    return out


def drop_unclosed_5m_bars(
    bars: Sequence[Bar5m], now_ist: Optional[datetime] = None
) -> List[Bar5m]:
    """
    Drop any 5-minute candle whose [bar_start, bar_start + 5m) window has not closed.

    Prevents repainting and lookahead bias when polling intra-candle.
    """
    if now_ist is None:
        return list(bars)
    cutoff = to_ist(now_ist)
    return [
        b
        for b in bars
        if to_ist(b.timestamp) + timedelta(minutes=5) <= cutoff
    ]


def parse_expiry_date(raw_expiry: Any) -> Optional[date]:
    if isinstance(raw_expiry, datetime):
        return raw_expiry.date()
    if isinstance(raw_expiry, date):
        return raw_expiry
    if isinstance(raw_expiry, str) and raw_expiry.strip():
        return date.fromisoformat(raw_expiry.strip()[:10])
    return None


def select_active_futures_row(
    instruments: Sequence[Mapping[str, Any]],
    fo_name: str = "NIFTY",
    now_ist: Optional[datetime] = None,
    rollover_on_expiry: bool = True,
    rollover_cutoff: time = time(14, 0),
    rollover_by_volume: bool = True,
    volume_by_symbol: Optional[Mapping[str, int]] = None,
) -> Dict[str, Any]:
    """
    Resolve the nearest active Futures instrument row from cached NFO instruments.

    Handles expiry-day rollover cleanly to the next-month contract either after
    `rollover_cutoff` IST or when next-month volume exceeds current-month volume.
    """
    ref_dt = to_ist(now_ist) if now_ist is not None else datetime.now(IST)
    today = ref_dt.date()

    candidates: List[Tuple[date, Dict[str, Any]]] = []
    for row in instruments:
        if row.get("name") != fo_name or row.get("instrument_type") != "FUT":
            continue
        exp = parse_expiry_date(row.get("expiry"))
        if exp is not None and exp >= today:
            candidates.append((exp, dict(row)))

    if not candidates:
        raise RuntimeError(f"No active FUT instruments found for {fo_name}")

    candidates.sort(key=lambda x: x[0])
    front_exp, front_row = candidates[0]

    if rollover_on_expiry and front_exp == today and len(candidates) >= 2:
        _, next_row = candidates[1]
        if ref_dt.time() >= rollover_cutoff:
            return next_row
        if rollover_by_volume and volume_by_symbol is not None:
            front_vol = int(volume_by_symbol.get(str(front_row.get("tradingsymbol", "")), 0))
            next_vol = int(volume_by_symbol.get(str(next_row.get("tradingsymbol", "")), 0))
            if next_vol > front_vol:
                return next_row

    return front_row


def align_spot_and_futures_5m(
    spot_bars: Any,
    fut_bars: Any,
    futures_symbol: str = "",
    now_ist: Optional[datetime] = None,
) -> Tuple[List[AlignedBar5m], float]:
    """
    Align 5-minute Nifty Spot and Futures candles strictly on Asia/Kolkata timestamps.

    Keeps Futures volume intact, computes per-candle basis (fut_close - spot_close),
    and maps Futures OHLC into Spot-equivalent coordinates (fut_ohlc - basis).
    """
    norm_spot = drop_unclosed_5m_bars(normalize_ohlcv_bars(spot_bars), now_ist=now_ist)
    norm_fut = drop_unclosed_5m_bars(normalize_ohlcv_bars(fut_bars), now_ist=now_ist)

    spot_by_ts: Dict[datetime, Bar5m] = {b.timestamp: b for b in norm_spot}
    fut_by_ts: Dict[datetime, Bar5m] = {b.timestamp: b for b in norm_fut}

    common_ts = sorted(set(spot_by_ts.keys()) & set(fut_by_ts.keys()))
    aligned: List[AlignedBar5m] = []
    latest_basis = 0.0

    for ts in common_ts:
        sb = spot_by_ts[ts]
        fb = fut_by_ts[ts]
        basis = fb.close - sb.close
        latest_basis = round(basis, 2)
        aligned.append(
            AlignedBar5m(
                timestamp=ts,
                open=round(fb.open - basis, 2),
                high=round(fb.high - basis, 2),
                low=round(fb.low - basis, 2),
                close=round(fb.close - basis, 2),
                volume=max(0, int(fb.volume)),
                spot_close=round(sb.close, 2),
                fut_close=round(fb.close, 2),
                basis=latest_basis,
            )
        )

    return aligned, latest_basis


def compute_atr_series(bars: Sequence[AlignedBar5m], period: int = 14) -> List[Optional[float]]:
    """Compute Wilder ATR(period) series aligned to `bars`."""
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if n < period or period <= 0:
        return out

    trs: List[float] = []
    for i, bar in enumerate(bars):
        if i == 0:
            tr = bar.high - bar.low
        else:
            prev_close = bars[i - 1].close
            tr = max(
                bar.high - bar.low,
                abs(bar.high - prev_close),
                abs(bar.low - prev_close),
            )
        trs.append(max(0.0, tr))

    atr_val = sum(trs[:period]) / float(period)
    out[period - 1] = atr_val
    for i in range(period, n):
        atr_val = ((atr_val * (period - 1)) + trs[i]) / float(period)
        out[i] = atr_val
    return out


def compute_volume_sma_series(
    bars: Sequence[AlignedBar5m], period: int = 20
) -> List[Optional[float]]:
    """Compute rolling SMA(volume, period) aligned to `bars`."""
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if n < period or period <= 0:
        return out

    running = sum(b.volume for b in bars[:period])
    out[period - 1] = running / float(period)
    for i in range(period, n):
        running += bars[i].volume - bars[i - period].volume
        out[i] = running / float(period)
    return out


class VolumetricOrderBlockEngine:
    """
    Deterministic Zerodha-only Volumetric Order Block (Supply & Demand) engine.

    Detects Bearish Supply and Bullish Demand zones on Spot-equivalent 5-minute
    bars using Futures signed volume delta, tracks ACTIVE/TESTED/INVALIDATED
    lifecycle, persists active state to disk, and exposes gating/confluence APIs.
    """

    def __init__(
        self,
        config: Optional[VolumetricOBConfig] = None,
        underlying: str = "NIFTY",
        state_path: Optional[Path] = None,
    ) -> None:
        self._cfg = config or VolumetricOBConfig()
        self._underlying = underlying.upper()
        if state_path is not None:
            self._state_path: Optional[Path] = Path(state_path)
        else:
            self._state_path = Path(self._cfg.state_dir) / f"volumetric_obs_{self._underlying.lower()}.json"

        self._zones: Dict[str, VolumetricOrderBlock] = {}
        self._latest_basis: float = 0.0
        self._futures_symbol: str = ""
        self._last_updated_ist: Optional[datetime] = None
        self._last_aligned_close: Optional[float] = None
        self._load_state()

    @property
    def active_zones(self) -> List[VolumetricOrderBlock]:
        return [z for z in self._zones.values() if z.state != OBState.INVALIDATED]

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
            for raw_zone in payload.get("zones", []):
                zone = VolumetricOrderBlock.from_dict(raw_zone)
                if zone.state != OBState.INVALIDATED:
                    self._zones[zone.zone_id] = zone
            self._latest_basis = float(payload.get("latest_basis", 0.0))
            self._futures_symbol = str(payload.get("futures_symbol", ""))
            last_upd = payload.get("last_updated_ist")
            if last_upd:
                self._last_updated_ist = to_ist(datetime.fromisoformat(str(last_upd)))
        except Exception:
            self._zones.clear()

    def save_state(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "underlying": self._underlying,
            "futures_symbol": self._futures_symbol,
            "latest_basis": round(self._latest_basis, 2),
            "last_updated_ist": (
                self._last_updated_ist.isoformat() if self._last_updated_ist is not None else None
            ),
            "zones": [z.to_dict() for z in self.active_zones],
        }
        tmp_path = self._state_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp_path.replace(self._state_path)

    def update(
        self,
        spot_bars: Any,
        fut_bars: Any,
        futures_symbol: str = "",
        now_ist: Optional[datetime] = None,
    ) -> List[VolumetricOrderBlock]:
        """
        Ingest Spot & Futures 5m bars, detect new OBs, update zone lifecycle,
        prune expired/invalidated zones, and persist state.
        """
        aligned, latest_basis = align_spot_and_futures_5m(
            spot_bars, fut_bars, futures_symbol=futures_symbol, now_ist=now_ist
        )
        if not aligned:
            return self.active_zones

        self._latest_basis = latest_basis
        if futures_symbol:
            self._futures_symbol = futures_symbol
        self._last_updated_ist = aligned[-1].timestamp
        self._last_aligned_close = aligned[-1].close

        self._detect_zones(aligned)
        self._advance_lifecycle(aligned)
        self._prune_zones(aligned)
        self.save_state()
        return self.active_zones

    def _detect_zones(self, aligned: Sequence[AlignedBar5m]) -> None:
        n = len(aligned)
        atr_series = compute_atr_series(aligned, self._cfg.atr_period)
        vol_sma_series = compute_volume_sma_series(aligned, self._cfg.vol_sma_period)
        signed_vols = [
            b.volume if b.close >= b.open else -b.volume for b in aligned
        ]

        min_idx = max(self._cfg.atr_period - 1, self._cfg.vol_sma_period - 1)
        swing_lb = max(1, self._cfg.swing_lookback)
        max_k = max(1, self._cfg.max_impulse_candles)

        for origin_idx in range(min_idx, n - 1):
            origin = aligned[origin_idx]
            atr_val = atr_series[origin_idx]
            vol_sma = vol_sma_series[origin_idx]
            if atr_val is None or atr_val <= 0 or vol_sma is None or vol_sma <= 0:
                continue

            is_green_origin = origin.close >= origin.open
            swing_start = max(0, origin_idx + 1 - swing_lb)

            if is_green_origin:
                prior_swing_low = min(b.low for b in aligned[swing_start : origin_idx + 1])
                for k in range(1, max_k + 1):
                    imp_end = origin_idx + k
                    if imp_end >= n:
                        break
                    imp_first = aligned[origin_idx + 1]
                    imp_last = aligned[imp_end]
                    if k == 1:
                        if imp_last.close >= imp_last.open:
                            continue
                        imp_body = imp_last.open - imp_last.close
                    else:
                        if imp_last.close >= imp_first.open:
                            continue
                        # Ensure intermediate impulse bars don't invalidate origin high
                        if any(b.close > origin.high for b in aligned[origin_idx + 1 : imp_end + 1]):
                            break
                        imp_body = imp_first.open - imp_last.close

                    if imp_body <= self._cfg.atr_mult * atr_val:
                        continue
                    if imp_last.close >= prior_swing_low:
                        continue

                    vol_delta = sum(signed_vols[origin_idx : imp_end + 1])
                    if vol_delta >= 0 or abs(vol_delta) < self._cfg.vol_mult * vol_sma:
                        continue

                    ob_high = origin.high
                    ob_low = origin.low if self._cfg.use_full_wick else origin.open
                    if ob_low > ob_high:
                        ob_low, ob_high = ob_high, ob_low

                    zone_id = f"BEARISH_{imp_last.timestamp.strftime('%Y%m%d_%H%M')}"
                    if zone_id not in self._zones:
                        self._zones[zone_id] = VolumetricOrderBlock(
                            zone_id=zone_id,
                            direction=OBDirection.BEARISH,
                            ob_low=round(ob_low, 2),
                            ob_high=round(ob_high, 2),
                            origin_ts=origin.timestamp,
                            formed_at=imp_last.timestamp,
                            vol_delta=int(vol_delta),
                            vol_ratio=round(abs(vol_delta) / vol_sma, 4),
                            atr_value=round(atr_val, 2),
                            impulse_body=round(imp_body, 2),
                            basis_at_formation=imp_last.basis,
                            futures_symbol=self._futures_symbol,
                        )
                    break
            else:
                prior_swing_high = max(b.high for b in aligned[swing_start : origin_idx + 1])
                for k in range(1, max_k + 1):
                    imp_end = origin_idx + k
                    if imp_end >= n:
                        break
                    imp_first = aligned[origin_idx + 1]
                    imp_last = aligned[imp_end]
                    if k == 1:
                        if imp_last.close <= imp_last.open:
                            continue
                        imp_body = imp_last.close - imp_last.open
                    else:
                        if imp_last.close <= imp_first.open:
                            continue
                        if any(b.close < origin.low for b in aligned[origin_idx + 1 : imp_end + 1]):
                            break
                        imp_body = imp_last.close - imp_first.open

                    if imp_body <= self._cfg.atr_mult * atr_val:
                        continue
                    if imp_last.close <= prior_swing_high:
                        continue

                    vol_delta = sum(signed_vols[origin_idx : imp_end + 1])
                    if vol_delta <= 0 or abs(vol_delta) < self._cfg.vol_mult * vol_sma:
                        continue

                    ob_low = origin.low
                    ob_high = origin.high if self._cfg.use_full_wick else origin.open
                    if ob_low > ob_high:
                        ob_low, ob_high = ob_high, ob_low

                    zone_id = f"BULLISH_{imp_last.timestamp.strftime('%Y%m%d_%H%M')}"
                    if zone_id not in self._zones:
                        self._zones[zone_id] = VolumetricOrderBlock(
                            zone_id=zone_id,
                            direction=OBDirection.BULLISH,
                            ob_low=round(ob_low, 2),
                            ob_high=round(ob_high, 2),
                            origin_ts=origin.timestamp,
                            formed_at=imp_last.timestamp,
                            vol_delta=int(vol_delta),
                            vol_ratio=round(abs(vol_delta) / vol_sma, 4),
                            atr_value=round(atr_val, 2),
                            impulse_body=round(imp_body, 2),
                            basis_at_formation=imp_last.basis,
                            futures_symbol=self._futures_symbol,
                        )
                    break

    def _advance_lifecycle(self, aligned: Sequence[AlignedBar5m]) -> None:
        for zone in list(self._zones.values()):
            if zone.state == OBState.INVALIDATED:
                continue
            for bar in aligned:
                if bar.timestamp <= zone.formed_at:
                    continue
                if zone.last_evaluated_ts is not None and bar.timestamp <= zone.last_evaluated_ts:
                    continue

                if zone.direction == OBDirection.BEARISH:
                    if bar.close > zone.ob_high:
                        zone.state = OBState.INVALIDATED
                        zone.last_evaluated_ts = bar.timestamp
                        break
                    if bar.low <= zone.ob_high and bar.high >= zone.ob_low:
                        zone.state = OBState.TESTED
                        zone.touch_count += 1
                        zone.last_touched_ts = bar.timestamp
                else:
                    if bar.close < zone.ob_low:
                        zone.state = OBState.INVALIDATED
                        zone.last_evaluated_ts = bar.timestamp
                        break
                    if bar.low <= zone.ob_high and bar.high >= zone.ob_low:
                        zone.state = OBState.TESTED
                        zone.touch_count += 1
                        zone.last_touched_ts = bar.timestamp

                zone.last_evaluated_ts = bar.timestamp

    def _prune_zones(self, aligned: Sequence[AlignedBar5m]) -> None:
        session_dates = sorted({b.timestamp.date() for b in aligned})
        allowed_dates = set(session_dates[-max(1, self._cfg.max_age_sessions) :])

        live: List[VolumetricOrderBlock] = []
        for zone in self._zones.values():
            if zone.state == OBState.INVALIDATED:
                continue
            if allowed_dates and zone.formed_at.date() not in allowed_dates and zone.formed_at.date() < min(allowed_dates):
                continue
            live.append(zone)

        max_per_side = max(1, self._cfg.max_zones_per_side)
        bearish = sorted(
            [z for z in live if z.direction == OBDirection.BEARISH],
            key=lambda z: z.formed_at,
            reverse=True,
        )[:max_per_side]
        bullish = sorted(
            [z for z in live if z.direction == OBDirection.BULLISH],
            key=lambda z: z.formed_at,
            reverse=True,
        )[:max_per_side]

        kept = {z.zone_id: z for z in (bearish + bullish)}
        self._zones = kept

    def is_data_stale(self, now_ist: Optional[datetime] = None) -> bool:
        if self._last_updated_ist is None:
            return True
        ref = to_ist(now_ist) if now_ist is not None else datetime.now(IST)
        # During live checks, compare against the latest closed 5m boundary + stale timeout.
        age_sec = (ref - self._last_updated_ist).total_seconds()
        return age_sec > float(self._cfg.stale_timeout_sec)

    def get_context(
        self,
        spot_price: float,
        buffer_pts: Optional[float] = None,
        now_ist: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Return structured OB context snapshot around `spot_price`."""
        buf = self._cfg.buffer_pts if buffer_pts is None else float(buffer_pts)
        active = self.active_zones
        bearish = [z for z in active if z.direction == OBDirection.BEARISH]
        bullish = [z for z in active if z.direction == OBDirection.BULLISH]

        # Nearest supply zone: prefer zones containing or above spot_price
        def _supply_sort_key(z: VolumetricOrderBlock) -> Tuple[int, float]:
            if z.ob_low <= spot_price <= z.ob_high:
                return (0, 0.0)
            if z.ob_low > spot_price:
                return (1, z.ob_low - spot_price)
            return (2, spot_price - z.ob_high)

        def _demand_sort_key(z: VolumetricOrderBlock) -> Tuple[int, float]:
            if z.ob_low <= spot_price <= z.ob_high:
                return (0, 0.0)
            if z.ob_high < spot_price:
                return (1, spot_price - z.ob_high)
            return (2, z.ob_low - spot_price)

        nearest_bearish = min(bearish, key=_supply_sort_key) if bearish else None
        nearest_bullish = min(bullish, key=_demand_sort_key) if bullish else None

        inside_supply = any(z.ob_low <= spot_price <= z.ob_high for z in bearish)
        inside_demand = any(z.ob_low <= spot_price <= z.ob_high for z in bullish)

        near_supply_buffer = any(
            (z.ob_low - buf) <= spot_price <= z.ob_high for z in bearish
        )
        near_demand_buffer = any(
            z.ob_low <= spot_price <= (z.ob_high + buf) for z in bullish
        )

        dist_to_supply: Optional[float] = None
        if nearest_bearish is not None:
            if nearest_bearish.ob_low <= spot_price <= nearest_bearish.ob_high:
                dist_to_supply = 0.0
            elif spot_price < nearest_bearish.ob_low:
                dist_to_supply = round(nearest_bearish.ob_low - spot_price, 2)
            else:
                dist_to_supply = round(nearest_bearish.ob_high - spot_price, 2)

        dist_to_demand: Optional[float] = None
        if nearest_bullish is not None:
            if nearest_bullish.ob_low <= spot_price <= nearest_bullish.ob_high:
                dist_to_demand = 0.0
            elif spot_price > nearest_bullish.ob_high:
                dist_to_demand = round(spot_price - nearest_bullish.ob_high, 2)
            else:
                dist_to_demand = round(spot_price - nearest_bullish.ob_low, 2)

        return {
            "active_bearish_obs": [z.to_dict() for z in bearish],
            "active_bullish_obs": [z.to_dict() for z in bullish],
            "nearest_bearish_ob": nearest_bearish.to_dict() if nearest_bearish else None,
            "nearest_bullish_ob": nearest_bullish.to_dict() if nearest_bullish else None,
            "dist_to_supply_pts": dist_to_supply,
            "dist_to_demand_pts": dist_to_demand,
            "inside_supply_zone": inside_supply,
            "inside_demand_zone": inside_demand,
            "near_supply_buffer": near_supply_buffer,
            "near_demand_buffer": near_demand_buffer,
            "supply_vol_delta": nearest_bearish.vol_delta if nearest_bearish else None,
            "supply_vol_ratio": nearest_bearish.vol_ratio if nearest_bearish else None,
            "supply_touch_count": nearest_bearish.touch_count if nearest_bearish else None,
            "demand_vol_delta": nearest_bullish.vol_delta if nearest_bullish else None,
            "demand_vol_ratio": nearest_bullish.vol_ratio if nearest_bullish else None,
            "demand_touch_count": nearest_bullish.touch_count if nearest_bullish else None,
            "futures_symbol": self._futures_symbol,
            "latest_basis": round(self._latest_basis, 2),
            "last_updated_ist": (
                self._last_updated_ist.isoformat() if self._last_updated_ist is not None else None
            ),
            "data_stale": self.is_data_stale(now_ist=now_ist),
        }

    def evaluate_entry_gate(
        self,
        direction: SignalDirection,
        ob_context: Mapping[str, Any],
        base_confidence: float,
    ) -> Tuple[bool, float, str, Dict[str, Any]]:
        """
        Apply OFF / SHADOW / FILTER_ONLY / CONFLUENCE entry gating & conviction scoring.

        Returns `(allowed, adjusted_confidence, reason_tag, structured_decision)`.
        """
        mode = self._cfg.mode.upper() if self._cfg.enabled else "OFF"
        if mode == "OFF" or direction == SignalDirection.NEUTRAL:
            return True, base_confidence, "", {"ob_mode": "OFF", "action": "BYPASS"}

        stale = bool(ob_context.get("data_stale", False))
        fail_open = self._cfg.fail_mode.upper() != "CLOSED"
        if stale:
            allowed_on_stale = fail_open if mode in {"FILTER_ONLY", "CONFLUENCE"} else True
            return (
                allowed_on_stale,
                base_confidence,
                "OBStaleFailOpen" if allowed_on_stale else "OBStaleFailClosed",
                {
                    "ob_mode": mode,
                    "action": "STALE_FAIL_OPEN" if allowed_on_stale else "STALE_BLOCKED",
                    "data_stale": True,
                },
            )

        would_block = False
        block_reason = ""
        if direction == SignalDirection.BULLISH_CE and ob_context.get("near_supply_buffer"):
            would_block = True
            nearest = ob_context.get("nearest_bearish_ob") or {}
            block_reason = (
                f"BlockedBySupplyOB({nearest.get('ob_low')}-{nearest.get('ob_high')},"
                f"dist={ob_context.get('dist_to_supply_pts')})"
            )
        elif direction == SignalDirection.BEARISH_PE and ob_context.get("near_demand_buffer"):
            would_block = True
            nearest = ob_context.get("nearest_bullish_ob") or {}
            block_reason = (
                f"BlockedByDemandOB({nearest.get('ob_low')}-{nearest.get('ob_high')},"
                f"dist={ob_context.get('dist_to_demand_pts')})"
            )

        would_boost = False
        boost_amount = 0.0
        confluence_reason = ""
        if not would_block:
            if direction == SignalDirection.BULLISH_CE and ob_context.get("near_demand_buffer"):
                ratio = float(ob_context.get("demand_vol_ratio") or 0.0)
                touches = int(ob_context.get("demand_touch_count") or 0)
                if ratio >= self._cfg.vol_mult and touches <= 2:
                    would_boost = True
                    boost_amount = self._cfg.confluence_boost * (1.0 if touches <= 1 else 0.5)
                    confluence_reason = f"DemandOBConfluence({ratio:.2f}x,t={touches})"
            elif direction == SignalDirection.BEARISH_PE and ob_context.get("near_supply_buffer"):
                ratio = float(ob_context.get("supply_vol_ratio") or 0.0)
                touches = int(ob_context.get("supply_touch_count") or 0)
                if ratio >= self._cfg.vol_mult and touches <= 2:
                    would_boost = True
                    boost_amount = self._cfg.confluence_boost * (1.0 if touches <= 1 else 0.5)
                    confluence_reason = f"SupplyOBConfluence({ratio:.2f}x,t={touches})"

        boosted_conf = round(min(1.0, base_confidence + boost_amount), 3)
        decision_meta: Dict[str, Any] = {
            "ob_mode": mode,
            "direction": direction.value,
            "would_block": would_block,
            "block_reason": block_reason,
            "would_boost": would_boost,
            "boost_amount": round(boost_amount, 3),
            "base_confidence": round(base_confidence, 3),
            "adjusted_confidence": boosted_conf if mode == "CONFLUENCE" else round(base_confidence, 3),
            "confluence_reason": confluence_reason,
            "dist_to_supply_pts": ob_context.get("dist_to_supply_pts"),
            "dist_to_demand_pts": ob_context.get("dist_to_demand_pts"),
            "futures_symbol": ob_context.get("futures_symbol"),
            "latest_basis": ob_context.get("latest_basis"),
            "data_stale": False,
        }

        if mode == "SHADOW":
            decision_meta["action"] = "SHADOW_LOG_ONLY"
            return True, base_confidence, "", decision_meta

        if mode == "FILTER_ONLY":
            if would_block:
                decision_meta["action"] = "BLOCKED"
                return False, base_confidence, block_reason, decision_meta
            decision_meta["action"] = "ALLOWED"
            return True, base_confidence, "", decision_meta

        # CONFLUENCE
        if would_block:
            decision_meta["action"] = "BLOCKED"
            return False, base_confidence, block_reason, decision_meta
        if would_boost:
            decision_meta["action"] = "BOOSTED"
            return True, boosted_conf, confluence_reason, decision_meta
        decision_meta["action"] = "ALLOWED"
        return True, base_confidence, "", decision_meta

    def evaluate_exit_advice(
        self,
        position: Position,
        ob_context: Mapping[str, Any],
        is_overnight_check: bool = False,
    ) -> Dict[str, Any]:
        """
        Provide non-blocking dynamic exit / partial-booking / overnight hold advice.

        Never blocks stop-losses or baseline exits.
        """
        mode = self._cfg.mode.upper() if self._cfg.enabled else "OFF"
        if mode == "OFF" or ob_context.get("data_stale"):
            return {
                "ob_mode": mode,
                "should_partial_book": False,
                "tighten_trailing_sl": False,
                "overnight_hold_warning": False,
                "reason": "",
            }

        is_ce = position.option_type.value == "CE"
        opposing_hit = bool(
            ob_context.get("near_supply_buffer")
            if is_ce
            else ob_context.get("near_demand_buffer")
        )
        opposing_ratio = float(
            (ob_context.get("supply_vol_ratio") if is_ce else ob_context.get("demand_vol_ratio"))
            or 0.0
        )
        opposing_touches = int(
            (ob_context.get("supply_touch_count") if is_ce else ob_context.get("demand_touch_count"))
            or 0
        )
        in_profit = position.pnl_pct > 0.0
        fresh_opposing = opposing_hit and opposing_touches <= 1
        multi_lot_available = (
            not position.partial_profit_booked
            and position.lot_size > 0
            and position.quantity >= position.lot_size * 2
        )

        would_partial = bool(in_profit and fresh_opposing and multi_lot_available)
        would_tighten = bool(in_profit and opposing_hit)
        would_warn_overnight = bool(
            is_overnight_check and opposing_hit and opposing_ratio >= self._cfg.vol_mult
        )

        zone_side = "SupplyOB" if is_ce else "DemandOB"
        reason = (
            f"Opposing{zone_side}(ratio={opposing_ratio:.2f}x,t={opposing_touches})"
            if opposing_hit
            else ""
        )

        if mode == "CONFLUENCE":
            return {
                "ob_mode": mode,
                "should_partial_book": would_partial,
                "tighten_trailing_sl": would_tighten,
                "overnight_hold_warning": would_warn_overnight,
                "reason": reason,
            }

        # SHADOW or FILTER_ONLY: advisory logging only, do not alter exits
        return {
            "ob_mode": mode,
            "should_partial_book": False,
            "tighten_trailing_sl": False,
            "overnight_hold_warning": False,
            "shadow_would_partial_book": would_partial,
            "shadow_would_tighten_sl": would_tighten,
            "shadow_overnight_warning": would_warn_overnight,
            "reason": reason,
        }
