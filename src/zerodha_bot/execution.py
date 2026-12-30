"""Order execution engine for paper simulation and live Zerodha Kite routing."""

from __future__ import annotations

import logging
import math
import time as time_mod
import uuid
from datetime import datetime
from typing import List, Optional

from .config import BotConfig
from .kite_adapter import BrokerClient, round_to_tick
from .models import (
    BotMode,
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TradeSignal,
)


def estimate_zerodha_option_charges(
    buy_price: float, sell_price: float, quantity: int
) -> float:
    """Estimate round-trip Zerodha F&O option charges (brokerage + STT + exchange + GST)."""
    buy_val = buy_price * quantity
    sell_val = sell_price * quantity
    turnover = buy_val + sell_val
    brokerage = 40.0
    stt = sell_val * 0.001
    exchange_txn = turnover * 0.0003503
    sebi = turnover * 0.000001
    stamp = buy_val * 0.00003
    gst = 0.18 * (brokerage + exchange_txn + sebi)
    return round(brokerage + stt + exchange_txn + sebi + stamp + gst, 2)


def capped_pct_points(price: float, pct: float, max_pts: float) -> float:
    """Return `price * pct / 100`, capped at `max_pts` when `max_pts > 0`."""
    raw = max(0.0, price) * (max(0.0, pct) / 100.0)
    if max_pts > 0:
        return min(raw, max_pts)
    return raw


def _round_up_to_tick(price: float, tick: float = 0.05) -> float:
    if tick <= 0:
        return round(price, 2)
    return round((math.ceil((price / tick) - 1e-9)) * tick, 2)


def brokerage_breakeven_price(
    entry_price: float,
    quantity: int,
    slippage_buffer_pts: float = 1.0,
) -> float:
    """Return tick-rounded option price that recovers round-trip Zerodha charges + slippage."""
    if entry_price <= 0:
        return 0.0
    qty = max(1, int(quantity))
    charges = estimate_zerodha_option_charges(entry_price, entry_price, qty)
    charges_per_unit = charges / float(qty)
    return round_to_tick(entry_price + charges_per_unit + max(0.0, slippage_buffer_pts))


def brokerage_plus_profit_price(
    entry_price: float,
    quantity: int,
    net_profit_inr: float = 0.0,
) -> float:
    """Return SL price (rounded up to 0.05 tick) locking >= `net_profit_inr` after Zerodha charges."""
    if entry_price <= 0:
        return 0.0
    qty = max(1, int(quantity))
    target_exit_approx = max(0.05, entry_price + max(0.0, net_profit_inr) / float(qty))
    charges = estimate_zerodha_option_charges(entry_price, target_exit_approx, qty)
    raw = entry_price + (max(0.0, net_profit_inr) + charges) / float(qty)
    return _round_up_to_tick(raw)


class ExecutionEngine:
    """Places entry, resting broker-side SL, and exit orders in paper or live mode."""

    def __init__(
        self,
        config: BotConfig,
        broker: BrokerClient,
        paper_slippage_bps: float = 15.0,
    ) -> None:
        self._cfg = config
        self._broker = broker
        self._slippage_bps = paper_slippage_bps
        self._paper_cash = 10_000_000.0

    def get_available_margin(self) -> float:
        if self._cfg.mode == BotMode.PAPER:
            return round(self._paper_cash, 2)
        return self._broker.get_available_margin()

    def open_position(
        self, signal: TradeSignal, quantity: int, now: Optional[datetime] = None
    ) -> tuple[Position, List[OrderResult]]:
        ts = now or datetime.now()
        contract = signal.contract
        orders: List[OrderResult] = []
        broker_sl_id: Optional[str] = None

        if self._cfg.mode == BotMode.PAPER:
            slip = 1.0 + (self._slippage_bps / 10_000.0)
            fill_price = round(signal.entry_price * slip, 2)
            entry_order = OrderResult(
                order_id=f"PAPER-{uuid.uuid4().hex[:10].upper()}",
                status=OrderStatus.COMPLETE,
                tradingsymbol=contract.tradingsymbol,
                side=Side.BUY,
                order_type=OrderType.MARKET,
                quantity=quantity,
                average_price=fill_price,
                timestamp=ts,
                tag="zbot_entry",
                message="Paper buy fill",
            )
            orders.append(entry_order)
            self._paper_cash -= fill_price * quantity
        else:
            tag = f"zb_e_{uuid.uuid4().hex[:10]}"
            use_limit = self._cfg.use_marketable_limit or bool(
                signal.metadata.get("prefer_marketable_limit")
            )
            if use_limit:
                limit_price = round_to_tick(
                    signal.entry_price * (1.0 + self._cfg.limit_slippage_buffer_pct / 100.0)
                )
                order_type = OrderType.LIMIT
            else:
                limit_price = 0.0
                order_type = OrderType.MARKET

            req = OrderRequest(
                tradingsymbol=contract.tradingsymbol,
                exchange=contract.exchange,
                side=Side.BUY,
                quantity=quantity,
                product=self._cfg.product,
                order_type=order_type,
                price=limit_price,
                tag=tag,
            )
            entry_order = self._submit_and_confirm_live_order(req, cancel_safely=False)
            if entry_order.status != OrderStatus.COMPLETE:
                raise RuntimeError(
                    f"Entry order {entry_order.order_id} did not fill (status={entry_order.status.value})"
                )
            orders.append(entry_order)
            fill_price = entry_order.average_price if entry_order.average_price > 0 else signal.entry_price

        sl_dist = capped_pct_points(
            fill_price, self._cfg.strategy.stop_loss_pct, self._cfg.strategy.max_stop_loss_pts
        )
        trig_dist = capped_pct_points(
            fill_price,
            self._cfg.strategy.trailing_trigger_pct,
            self._cfg.strategy.trailing_max_trigger_pts,
        )
        if (
            self._cfg.strategy.exit_mode.upper() == "INR_PROFIT_STAIRCASE"
            and signal.stop_loss > 0
            and signal.stop_loss < fill_price
        ):
            stop_loss = round_to_tick(max(0.5, float(signal.stop_loss)))
        else:
            stop_loss = round_to_tick(max(0.5, fill_price - sl_dist))

        if (
            self._cfg.strategy.exit_mode.upper() == "INR_PROFIT_STAIRCASE"
            and self._cfg.strategy.partial_tp_trigger_pct > 0
        ):
            target = round_to_tick(
                fill_price * (1.0 + self._cfg.strategy.partial_tp_trigger_pct / 100.0)
            )
        else:
            target = round_to_tick(fill_price + trig_dist)

        if self._cfg.mode == BotMode.LIVE and self._cfg.enable_broker_sl_order:
            sl_req = self._build_broker_sl_request(
                tradingsymbol=contract.tradingsymbol,
                exchange=contract.exchange,
                quantity=quantity,
                trigger_price=stop_loss,
            )
            sl_order = self._broker.place_order(sl_req)
            broker_sl_id = sl_order.order_id
            orders.append(sl_order)

        pos = Position(
            position_id=f"POS-{uuid.uuid4().hex[:8].upper()}",
            underlying=signal.underlying,
            tradingsymbol=contract.tradingsymbol,
            exchange=contract.exchange,
            expiry=contract.expiry,
            strike=contract.strike,
            option_type=contract.option_type,
            quantity=quantity,
            lot_size=contract.lot_size,
            initial_quantity=quantity,
            partial_profit_booked=False,
            partial_realized_pnl=0.0,
            entry_price=fill_price,
            current_price=fill_price,
            stop_loss=stop_loss,
            target=target,
            highest_price=fill_price,
            trailing_active=False,
            opened_at=ts,
            entry_order_id=entry_order.order_id,
            broker_sl_order_id=broker_sl_id,
            reason=signal.reason,
        )
        return pos, orders

    def _await_fill(self, initial: OrderResult) -> OrderResult:
        """Poll order status up to entry_fill_timeout_seconds for marketable LIMIT fills."""
        current = initial
        if current.status not in (OrderStatus.OPEN, OrderStatus.PENDING):
            return current
        deadline = time_mod.monotonic() + max(0.0, self._cfg.entry_fill_timeout_seconds)
        poll_interval = max(0.05, self._cfg.entry_fill_poll_interval_seconds)
        while time_mod.monotonic() < deadline:
            time_mod.sleep(poll_interval)
            latest = self._broker.get_order_status(current.order_id)
            if latest is None:
                continue
            current = latest
            if current.status not in (OrderStatus.OPEN, OrderStatus.PENDING):
                break
        return current

    def _sl_limit_price(self, trigger_price: float) -> float:
        if self._cfg.broker_sl_order_type != "SL":
            return 0.0
        buf = max(0.1, self._cfg.broker_sl_limit_buffer_pct) / 100.0
        return round_to_tick(max(0.05, trigger_price * (1.0 - buf)))

    def _build_broker_sl_request(
        self,
        tradingsymbol: str,
        exchange: str,
        quantity: int,
        trigger_price: float,
    ) -> OrderRequest:
        order_type = OrderType.SL if self._cfg.broker_sl_order_type == "SL" else OrderType.SLM
        limit_price = self._sl_limit_price(trigger_price)
        return OrderRequest(
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            side=Side.SELL,
            quantity=quantity,
            product=self._cfg.product,
            order_type=order_type,
            price=limit_price,
            trigger_price=round_to_tick(trigger_price),
            tag=f"zb_sl_{uuid.uuid4().hex[:8]}",
        )

    def _submit_idempotent(self, req: OrderRequest) -> OrderResult:
        try:
            return self._broker.place_order(req)
        except Exception:
            existing = self._broker.find_order_by_tag(req.tag)
            if existing is not None:
                return existing
            raise

    def _submit_and_confirm_live_order(
        self, req: OrderRequest, cancel_safely: bool = True
    ) -> OrderResult:
        """Submit live order, await fill/terminal status, and cancel lingering open orders."""
        order = self._submit_idempotent(req)
        order = self._await_fill(order)
        if order.status in (OrderStatus.OPEN, OrderStatus.PENDING):
            if cancel_safely:
                self._safe_cancel_order(order.order_id)
            else:
                self._broker.cancel_order(order.order_id)
            final_check = self._broker.get_order_status(order.order_id)
            if final_check is not None:
                order = final_check
        return order

    def _resize_or_replace_broker_sl(self, position: Position, target_qty: int) -> bool:
        """Adjust resting broker SL quantity (or cancel/replace if modify fails)."""
        if not position.broker_sl_order_id or position.manual_override:
            return False
        if target_qty <= 0:
            self._safe_cancel_order(position.broker_sl_order_id)
            position.broker_sl_order_id = None
            return True
        trig = round_to_tick(position.stop_loss)
        lim = self._sl_limit_price(trig)
        try:
            ok = self._broker.modify_order(
                position.broker_sl_order_id,
                trigger_price=trig,
                price=lim,
                quantity=target_qty,
            )
            if ok is False:
                raise RuntimeError("modify_order returned False")
            return True
        except Exception:
            if self._check_external_sl_removal(position):
                return False
            self._safe_cancel_order(position.broker_sl_order_id)
            sl_req = self._build_broker_sl_request(
                tradingsymbol=position.tradingsymbol,
                exchange=position.exchange,
                quantity=target_qty,
                trigger_price=trig,
            )
            new_sl = self._broker.place_order(sl_req)
            if new_sl.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
                position.broker_sl_order_id = None
                return False
            position.broker_sl_order_id = new_sl.order_id
            return True

    def _safe_cancel_order(self, order_id: str) -> None:
        """Cancel a broker order without crashing if already filled, cancelled, or expired."""
        try:
            self._broker.cancel_order(order_id)
        except Exception as exc:
            logging.getLogger("zerodha_bot.execution").warning(
                "Ignored cancel_order(%s) failure: %s", order_id, exc
            )

    def _check_external_sl_removal(self, position: Position) -> bool:
        """
        Return True if the resting broker SL order was externally cancelled/rejected by the user/exchange,
        marking `position.manual_override = True` so the bot will NOT re-place or auto-manage SL/TP.
        """
        if not position.broker_sl_order_id:
            return position.manual_override
        sl_stat = self._broker.get_order_status(position.broker_sl_order_id)
        if sl_stat and sl_stat.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
            position.broker_sl_order_id = None
            position.manual_override = True
            return True
        return False

    def sync_trailing_sl_with_broker(self, position: Position, prev_sl: float) -> None:
        """Modify resting broker-side SL / SL-M order upward when trailing SL advances."""
        if (
            self._cfg.mode != BotMode.LIVE
            or position.manual_override
            or not position.broker_sl_order_id
            or position.stop_loss <= prev_sl
        ):
            return
        if self._check_external_sl_removal(position):
            return
        trig = round_to_tick(position.stop_loss)
        lim = self._sl_limit_price(trig)
        try:
            self._broker.modify_order(
                position.broker_sl_order_id,
                trigger_price=trig,
                price=lim,
            )
        except Exception as exc:
            if not self._check_external_sl_removal(position):
                logging.getLogger("zerodha_bot.execution").warning(
                    "SL modify failed for %s (%s): %s",
                    position.tradingsymbol,
                    position.broker_sl_order_id,
                    exc,
                )

    def partial_close_position(
        self,
        position: Position,
        sell_quantity: int,
        exit_price_hint: float,
        exit_reason: str,
        now: Optional[datetime] = None,
    ) -> tuple[OrderResult, float]:
        """Book partial profit after freeing resting broker SL margin, verifying fill status."""
        ts = now or datetime.now()
        sell_qty = min(sell_quantity, position.quantity)

        if self._cfg.mode == BotMode.PAPER:
            slip = 1.0 - (self._slippage_bps / 10_000.0)
            fill_price = round(max(0.05, exit_price_hint * slip), 2)
            order = OrderResult(
                order_id=f"PAPER-{uuid.uuid4().hex[:10].upper()}",
                status=OrderStatus.COMPLETE,
                tradingsymbol=position.tradingsymbol,
                side=Side.SELL,
                order_type=OrderType.MARKET,
                quantity=sell_qty,
                average_price=fill_price,
                timestamp=ts,
                tag="zbot_ptp",
                message=f"Paper partial sell ({exit_reason})",
            )
            self._paper_cash += fill_price * sell_qty
        else:
            remaining_qty = max(0, position.quantity - sell_qty)
            sl_resized = False
            if position.broker_sl_order_id and not position.manual_override:
                sl_stat = self._broker.get_order_status(position.broker_sl_order_id)
                if sl_stat and sl_stat.status == OrderStatus.COMPLETE:
                    sl_fill = sl_stat.average_price if sl_stat.average_price > 0 else exit_price_hint
                    self._finalize_closed_position(position, sl_fill, "BROKER_SL_HIT", ts)
                    return sl_stat, 0.0
                if self._check_external_sl_removal(position):
                    return (
                        OrderResult(
                            order_id=f"CANCELLED-{uuid.uuid4().hex[:8].upper()}",
                            status=OrderStatus.CANCELLED,
                            tradingsymbol=position.tradingsymbol,
                            side=Side.SELL,
                            order_type=OrderType.MARKET,
                            quantity=sell_qty,
                            average_price=0.0,
                            timestamp=ts,
                            tag="zbot_ptp_skip",
                            message="Skipped partial TP because broker SL was externally removed",
                        ),
                        0.0,
                    )
                # Reduce/free resting broker SL qty BEFORE selling so Zerodha does not require short margin.
                sl_resized = self._resize_or_replace_broker_sl(position, remaining_qty)

            req = OrderRequest(
                tradingsymbol=position.tradingsymbol,
                exchange=position.exchange,
                side=Side.SELL,
                quantity=sell_qty,
                product=self._cfg.product,
                order_type=OrderType.MARKET,
                tag=f"zb_p_{uuid.uuid4().hex[:10]}",
            )
            order = self._submit_and_confirm_live_order(req, cancel_safely=True)
            if order.status != OrderStatus.COMPLETE:
                if sl_resized and not position.manual_override and position.quantity > 0:
                    self._resize_or_replace_broker_sl(position, position.quantity)
                logging.getLogger("zerodha_bot.execution").warning(
                    "Partial SELL %d %s (%s) did not complete (status=%s): %s",
                    sell_qty,
                    position.tradingsymbol,
                    exit_reason,
                    order.status.value,
                    order.message,
                )
                return order, 0.0
            fill_price = order.average_price if order.average_price > 0 else exit_price_hint

        charges = estimate_zerodha_option_charges(position.entry_price, fill_price, sell_qty)
        gross_pnl = (fill_price - position.entry_price) * sell_qty
        net_partial = round(gross_pnl - charges, 2)

        position.quantity -= sell_qty
        position.charges = round(position.charges + charges, 2)
        position.partial_realized_pnl = round(position.partial_realized_pnl + net_partial, 2)
        position.current_price = fill_price

        if self._cfg.mode == BotMode.PAPER:
            self._paper_cash -= charges

        return order, net_partial

    def _finalize_closed_position(
        self,
        position: Position,
        fill_price: float,
        exit_reason: str,
        ts: datetime,
    ) -> None:
        charges = estimate_zerodha_option_charges(position.entry_price, fill_price, position.quantity)
        gross_pnl = (fill_price - position.entry_price) * position.quantity
        remaining_net = round(gross_pnl - charges, 2)
        position.current_price = fill_price
        position.exit_price = fill_price
        position.closed_at = ts
        position.exit_reason = exit_reason
        position.charges = round(position.charges + charges, 2)
        position.realized_pnl = round(position.partial_realized_pnl + remaining_net, 2)
        position.broker_sl_order_id = None

    def close_position(
        self,
        position: Position,
        exit_price_hint: float,
        exit_reason: str,
        now: Optional[datetime] = None,
    ) -> OrderResult:
        ts = now or datetime.now()

        if self._cfg.mode == BotMode.PAPER:
            slip = 1.0 - (self._slippage_bps / 10_000.0)
            fill_price = round(max(0.05, exit_price_hint * slip), 2)
            order = OrderResult(
                order_id=f"PAPER-{uuid.uuid4().hex[:10].upper()}",
                status=OrderStatus.COMPLETE,
                tradingsymbol=position.tradingsymbol,
                side=Side.SELL,
                order_type=OrderType.MARKET,
                quantity=position.quantity,
                average_price=fill_price,
                timestamp=ts,
                tag="zbot_exit",
                message=f"Paper sell fill ({exit_reason})",
            )
            self._paper_cash += fill_price * position.quantity
        else:
            # Check/cancel resting broker SL order BEFORE placing exit sell to prevent double-sell.
            cancelled_sl = False
            if position.broker_sl_order_id:
                sl_status = self._broker.get_order_status(position.broker_sl_order_id)
                if sl_status and sl_status.status == OrderStatus.COMPLETE:
                    fill_price = (
                        sl_status.average_price if sl_status.average_price > 0 else exit_price_hint
                    )
                    self._finalize_closed_position(
                        position, fill_price, "BROKER_SL_HIT", ts
                    )
                    return sl_status
                if sl_status is None or sl_status.status not in (
                    OrderStatus.CANCELLED,
                    OrderStatus.REJECTED,
                ):
                    self._safe_cancel_order(position.broker_sl_order_id)
                    cancelled_sl = True

            req = OrderRequest(
                tradingsymbol=position.tradingsymbol,
                exchange=position.exchange,
                side=Side.SELL,
                quantity=position.quantity,
                product=self._cfg.product,
                order_type=OrderType.MARKET,
                tag=f"zb_x_{uuid.uuid4().hex[:10]}",
            )
            order = self._submit_and_confirm_live_order(req, cancel_safely=True)
            if order.status != OrderStatus.COMPLETE:
                if (
                    cancelled_sl
                    and self._cfg.enable_broker_sl_order
                    and not position.manual_override
                    and position.quantity > 0
                ):
                    sl_req = self._build_broker_sl_request(
                        tradingsymbol=position.tradingsymbol,
                        exchange=position.exchange,
                        quantity=position.quantity,
                        trigger_price=position.stop_loss,
                    )
                    new_sl = self._broker.place_order(sl_req)
                    position.broker_sl_order_id = (
                        new_sl.order_id
                        if new_sl.status not in (OrderStatus.REJECTED, OrderStatus.CANCELLED)
                        else None
                    )
                logging.getLogger("zerodha_bot.execution").warning(
                    "Exit SELL %d %s (%s) did not complete (status=%s): %s",
                    position.quantity,
                    position.tradingsymbol,
                    exit_reason,
                    order.status.value,
                    order.message,
                )
                return order
            fill_price = order.average_price if order.average_price > 0 else exit_price_hint

        rem_charges = estimate_zerodha_option_charges(position.entry_price, fill_price, position.quantity)
        self._finalize_closed_position(position, fill_price, exit_reason, ts)
        if self._cfg.mode == BotMode.PAPER:
            self._paper_cash -= rem_charges
        return order

    def reconcile_live_positions(
        self, open_positions: List[Position], now: Optional[datetime] = None
    ) -> List[Position]:
        """Detect external broker SL cancellation (manual override), manual exits, or broker SL fills."""
        if self._cfg.mode != BotMode.LIVE or not open_positions:
            return []
        ts = now or datetime.now()
        net = self._broker.get_net_positions()
        reconciled: List[Position] = []
        for pos in open_positions:
            if not pos.is_open:
                continue
            broker_qty = net.get(pos.tradingsymbol, 0)
            if broker_qty > 0:
                if pos.broker_sl_order_id and not pos.manual_override:
                    self._check_external_sl_removal(pos)
                continue

            ltp = pos.current_price
            if pos.broker_sl_order_id:
                sl_stat = self._broker.get_order_status(pos.broker_sl_order_id)
                if sl_stat and sl_stat.status == OrderStatus.COMPLETE:
                    ltp = sl_stat.average_price or ltp
                    self._finalize_closed_position(pos, ltp, "BROKER_SL_HIT", ts)
                    reconciled.append(pos)
                    continue
                if sl_stat is None or sl_stat.status not in (
                    OrderStatus.CANCELLED,
                    OrderStatus.REJECTED,
                ):
                    self._safe_cancel_order(pos.broker_sl_order_id)

            manual_fill = self._broker.find_latest_exit_fill(
                pos.tradingsymbol, since=pos.opened_at, target_qty=pos.quantity
            )
            if manual_fill is not None and manual_fill.average_price > 0:
                ltp = manual_fill.average_price
            self._finalize_closed_position(pos, ltp, "MANUAL_OR_BROKER_EXIT", ts)
            reconciled.append(pos)
        return reconciled
