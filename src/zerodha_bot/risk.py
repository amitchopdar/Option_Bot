"""Risk management, position sizing, freeze-qty slicing, and daily loss kill-switch."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import List, Optional, Tuple

from .config import RiskConfig, UnderlyingSpec
from .models import Position, TradeSignal


@dataclass
class RiskDecision:
    allowed: bool
    reason: str
    quantity: int = 0


def split_freeze_slices(quantity: int, lot_size: int, freeze_qty: int) -> List[int]:
    """Split a total quantity into exchange freeze-compliant slices."""
    if quantity <= 0:
        return []
    if freeze_qty <= 0 or quantity <= freeze_qty:
        return [quantity]
    max_slice = max(lot_size, (freeze_qty // lot_size) * lot_size)
    slices: List[int] = []
    remaining = quantity
    while remaining > 0:
        chunk = min(remaining, max_slice)
        slices.append(chunk)
        remaining -= chunk
    return slices


class RiskManager:
    """Enforces capital limits, rolling daily loss kill-switch, cooldowns, and lot sizing."""

    def __init__(self, config: RiskConfig) -> None:
        self._cfg = config
        self._current_day: date = date.today()
        self._trades_today: int = 0
        self._realized_pnl_today: float = 0.0
        self._peak_realized_pnl_today: float = 0.0
        self._last_sl_time: Optional[datetime] = None

    def reset_if_new_day(self, now: datetime) -> None:
        if now.date() != self._current_day:
            self._current_day = now.date()
            self._trades_today = 0
            self._realized_pnl_today = 0.0
            self._peak_realized_pnl_today = 0.0
            self._last_sl_time = None

    def restore_daily_state(
        self,
        trades_today: int,
        realized_pnl_today: float,
        peak_realized_pnl_today: Optional[float] = None,
    ) -> None:
        self._trades_today = trades_today
        self._realized_pnl_today = realized_pnl_today
        base_peak = (
            peak_realized_pnl_today
            if peak_realized_pnl_today is not None
            else realized_pnl_today
        )
        self._peak_realized_pnl_today = max(0.0, float(base_peak), realized_pnl_today)

    @property
    def peak_realized_pnl_today(self) -> float:
        return self._peak_realized_pnl_today

    @property
    def kill_switch_floor_inr(self) -> float:
        return self._peak_realized_pnl_today - abs(self._cfg.max_daily_loss_inr)

    def realized_pnl_today(self, open_positions: Optional[List[Position]] = None) -> float:
        partial_open = sum(
            p.partial_realized_pnl
            for p in (open_positions or [])
            if p.is_open and not p.manual_override
        )
        return self._realized_pnl_today + partial_open

    def sync_realized_peak(
        self, open_positions: Optional[List[Position]], now: datetime
    ) -> float:
        self.reset_if_new_day(now)
        cur_realized = self.realized_pnl_today(open_positions)
        if cur_realized > self._peak_realized_pnl_today:
            self._peak_realized_pnl_today = cur_realized
        return self._peak_realized_pnl_today

    def record_entry(self, now: datetime) -> None:
        self.reset_if_new_day(now)
        self._trades_today += 1

    def record_exit(
        self,
        realized_pnl: float,
        exit_reason: str,
        now: datetime,
        open_positions: Optional[List[Position]] = None,
    ) -> None:
        self.reset_if_new_day(now)
        self._realized_pnl_today += realized_pnl
        self.sync_realized_peak(open_positions, now)
        if exit_reason in {"STOP_LOSS", "TRAILING_SL", "BREAKEVEN_SL", "BROKER_SL_HIT"} and realized_pnl < 0:
            self._last_sl_time = now

    def total_daily_pnl(self, open_positions: List[Position]) -> float:
        unrealized = sum(
            p.unrealized_pnl for p in open_positions if p.is_open and not p.manual_override
        )
        return self.realized_pnl_today(open_positions) + unrealized

    def is_kill_switch_triggered(self, open_positions: List[Position]) -> bool:
        return self.total_daily_pnl(open_positions) <= self.kill_switch_floor_inr

    def evaluate_entry(
        self,
        signal: TradeSignal,
        spec: UnderlyingSpec,
        open_positions: List[Position],
        available_margin: float,
        now: datetime,
    ) -> RiskDecision:
        self.reset_if_new_day(now)

        if self.is_kill_switch_triggered(open_positions):
            return RiskDecision(
                False,
                f"Daily rolling kill-switch triggered (PnL <= INR {self.kill_switch_floor_inr:.2f})",
            )

        active = [p for p in open_positions if p.is_open]
        if len(active) >= self._cfg.max_open_positions:
            return RiskDecision(False, f"Max open positions ({self._cfg.max_open_positions}) reached")

        if any(p.underlying == signal.underlying for p in active):
            return RiskDecision(False, f"Position already open for {signal.underlying}")

        if self._trades_today >= self._cfg.max_trades_per_day:
            return RiskDecision(False, f"Max trades per day ({self._cfg.max_trades_per_day}) reached")

        if self._last_sl_time is not None:
            elapsed = (now - self._last_sl_time).total_seconds()
            if elapsed < self._cfg.cooldown_after_sl_seconds:
                remaining = int(self._cfg.cooldown_after_sl_seconds - elapsed)
                return RiskDecision(False, f"SL cooldown active ({remaining}s left)")

        qty, size_reason = self.calculate_quantity(signal, spec, available_margin)
        if qty <= 0:
            return RiskDecision(False, size_reason)

        return RiskDecision(True, "OK", quantity=qty)

    def calculate_quantity(
        self,
        signal: TradeSignal,
        spec: UnderlyingSpec,
        available_margin: float,
    ) -> Tuple[int, str]:
        lot_size = signal.contract.lot_size or spec.lot_size
        entry = signal.entry_price
        if entry <= 0:
            return 0, "Invalid option price"

        lots = max(1, self._cfg.lots_by_underlying.get(spec.symbol, self._cfg.lots_per_trade))
        qty = lots * lot_size
        if qty > spec.freeze_qty:
            max_freeze_lots = max(1, spec.freeze_qty // lot_size)
            qty = max_freeze_lots * lot_size

        total_cost = entry * qty
        margin_buf = max(0.0, self._cfg.min_margin_buffer_inr)
        required_margin = total_cost + margin_buf
        if available_margin < required_margin:
            return (
                0,
                f"Order cost + INR {margin_buf:.0f} buffer (INR {required_margin:.0f}) "
                f"exceeds available margin (INR {available_margin:.0f})",
            )

        return qty, "OK"
