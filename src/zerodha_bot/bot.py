"""Main trading bot orchestrator."""

from __future__ import annotations

import json
import logging
import math
import threading
import time as time_mod
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .config import BotConfig, UnderlyingSpec
from .execution import ExecutionEngine
from .indicators import ema_series
from .kite_adapter import BrokerClient, KiteConnectClient, SimulatedMarketFeed
from .models import ArmedTrigger, Bar1m, BotMode, OptionChainSnapshot, OptionType, OrderResult, OrderStatus, Position, TradeSignal
from .notifier import Notifier, NullNotifier, TelegramNotifier
from .option_chain import OptionChainAnalyzer, is_expiry_or_minus_one_day
from .risk import RiskManager
from .storage import BotStorage
from .strategy import OptionBuyingStrategy
from .telegram_control import TelegramCommandHandler, update_env_key
from .volumetric_order_blocks import VolumetricOrderBlockEngine, floor_5m, to_ist

IST = ZoneInfo("Asia/Kolkata")
INDEX_ENTRY_PRIORITY: Dict[str, int] = {"BANKNIFTY": 0, "NIFTY": 1, "SENSEX": 2}


@dataclass
class CycleReport:
    timestamp: datetime
    underlyings_scanned: int
    signals_generated: int
    orders_opened: int
    orders_closed: int
    open_positions: int
    daily_pnl: float
    kill_switch_active: bool


class TradingBot:
    """Coordinates futures/option 1m data, chain analytics, strategy, risk, and execution."""

    def __init__(
        self,
        config: BotConfig,
        broker: Optional[BrokerClient] = None,
        storage: Optional[BotStorage] = None,
        logger: Optional[logging.Logger] = None,
        notifier: Optional[Notifier] = None,
        env_path: Optional[Path] = None,
        tg_handler: Optional[TelegramCommandHandler] = None,
        wait_for_auth: bool = False,
    ) -> None:
        self._cfg = config
        self._env_path = env_path
        self._log = logger or logging.getLogger("zerodha_bot")
        if notifier is not None:
            self._notifier = notifier
        elif config.telegram_bot_token and config.telegram_chat_id:
            self._notifier = TelegramNotifier(
                config.telegram_bot_token, config.telegram_chat_id
            )
        else:
            self._notifier = NullNotifier()

        self._storage = storage or BotStorage(config.db_path)
        self._analyzer = OptionChainAnalyzer()
        self._strategy = OptionBuyingStrategy(config.strategy, self._analyzer)
        self._risk = RiskManager(config.risk)
        self._open_positions: List[Position] = self._storage.load_open_positions(config.mode.value)
        daily = self._storage.get_daily_summary(datetime.now(IST).date(), config.mode.value)
        self._risk.restore_daily_state(
            daily["trades_opened"],
            daily["closed_realized_pnl"],
            peak_realized_pnl_today=daily["peak_realized_pnl"],
        )
        self._risk.sync_realized_peak(self._open_positions, datetime.now(IST).replace(tzinfo=None))
        self._paused: bool = False
        self._eod_summary_sent_date: Optional[date] = None
        self._kill_switch_alert_sent_date: Optional[date] = None
        self._morning_login_prompted_date: Optional[date] = None
        self._token_refreshed_date: Optional[date] = None
        self._auth_blocked_today: bool = False
        self._ob_engines: Dict[str, VolumetricOrderBlockEngine] = {}
        self._last_ob_bucket: Dict[str, datetime] = {}
        self._trigger_lock = threading.Lock()
        self._trigger_wake_event = threading.Event()
        self._armed_triggers: Dict[str, List[ArmedTrigger]] = {}
        self._pending_trigger_hits: List[Tuple[ArmedTrigger, float, int, int]] = []
        self._ws_spike_watch: Dict[int, Dict[str, Any]] = {}
        self._pending_spike_signals: List[
            Tuple[TradeSignal, UnderlyingSpec, date, Tuple[int, float, float]]
        ] = []
        self._ws_spike_skip_until: Dict[str, datetime] = {}
        self._ws_pos_lock = threading.Lock()
        self._pos_id_to_token: Dict[str, int] = {}
        self._ws_pos_watch: Dict[int, Dict[str, float]] = {}
        self._order_fail_alert_ts: Dict[str, datetime] = {}

        if config.volumetric_ob.enabled and config.volumetric_ob.mode.upper() != "OFF":
            state_dir = Path(config.volumetric_ob.state_dir)
            if config.volumetric_ob.state_dir == "data/ob_state" and config.db_path != "data/zerodha_bot.sqlite":
                state_dir = Path(config.db_path).parent / "ob_state"
            if "NIFTY" in config.underlyings:
                self._ob_engines["NIFTY"] = VolumetricOrderBlockEngine(
                    config=config.volumetric_ob,
                    underlying="NIFTY",
                    state_path=state_dir / "volumetric_obs_nifty.json",
                )

        self._broker: Optional[BrokerClient] = None
        if tg_handler is not None:
            self._tg_handler: Optional[TelegramCommandHandler] = tg_handler
        elif config.telegram_bot_token and config.telegram_chat_id:
            self._tg_handler = TelegramCommandHandler(
                bot_token=config.telegram_bot_token,
                chat_id=config.telegram_chat_id,
                notifier=self._notifier,
                login_url_fn=self._get_login_url,
                token_refresh_fn=self._refresh_kite_token_from_request,
                status_fn=self._format_status,
                pause_fn=self._pause_entries,
                resume_fn=self._resume_entries,
                squareoff_fn=self._squareoff_all_telegram,
            )
        else:
            self._tg_handler = None

        if broker is not None:
            self._broker = broker
            self._broker.validate_session()
        elif config.use_simulated_feed:
            self._broker = SimulatedMarketFeed()
            self._broker.validate_session()
        else:
            self._init_live_broker(config.kite_access_token, wait_for_auth=wait_for_auth)

        assert self._broker is not None
        self._broker.set_ws_tick_callback(self._on_ws_tick)
        self._execution = ExecutionEngine(config, self._broker)
        self._notifier.send(
            "OPTION-BOT STARTED",
            f"Mode={config.mode.value} Product={config.product.value} "
            f"Underlyings={','.join(config.underlyings)} Lots={config.risk.lots_per_trade} "
            f"Open={len(self._open_positions)}",
        )

    def _get_login_url(self) -> str:
        if not self._cfg.kite_api_key:
            raise ValueError("KITE_API_KEY is not configured in .env")
        return KiteConnectClient.generate_login_url(self._cfg.kite_api_key)

    def _format_status(self) -> str:
        daily = self._storage.get_daily_summary(datetime.now(IST).date(), self._cfg.mode.value)
        open_lines = [
            f"- {p.tradingsymbol} qty={p.quantity} entry={p.entry_price:.2f} ltp={p.current_price:.2f} sl={p.stop_loss:.2f}"
            + (" [MANUAL OVERRIDE]" if p.manual_override else "")
            for p in self.open_positions
        ]
        pos_block = "\n".join(open_lines) if open_lines else "None"
        state = "PAUSED" if self._paused else "ACTIVE"
        manual_unrealized = sum(
            p.unrealized_pnl for p in self.open_positions if p.manual_override
        )
        manual_block = ""
        if (
            daily["manual_trades_closed"] > 0
            or daily["manual_open_positions"] > 0
            or daily["manual_realized_pnl"] != 0.0
        ):
            manual_total = daily["manual_realized_pnl"] + manual_unrealized
            manual_block = (
                f"\nManual Override PnL (Separate, Excl. from Bot/Kill-Switch): INR {manual_total:.2f} "
                f"(Realized: INR {daily['manual_realized_pnl']:.2f} | Closed: {daily['manual_trades_closed']})"
            )
        return (
            f"State: {state} | Mode: {self._cfg.mode.value} ({self._cfg.product.value})\n"
            f"Bot Trades Today: {daily['trades_opened']} opened / {daily['trades_closed']} closed\n"
            f"Bot Realized PnL: INR {daily['realized_pnl']:.2f} (Charges: INR {daily['total_charges']:.2f})\n"
            f"Bot Daily PnL: INR {self._risk.total_daily_pnl(self._open_positions):.2f} "
            f"(Realized Peak: INR {self._risk.peak_realized_pnl_today:.2f} | "
            f"Rolling Kill-Switch: INR {self._risk.kill_switch_floor_inr:.2f})"
            f"{manual_block}\n"
            f"Open Positions:\n{pos_block}"
        )

    def _compute_ws_watch_bounds(self, pos: Position) -> Tuple[float, float]:
        """Return (next_profit_milestone_ltp, stop_loss_floor) for instant WS wakeup."""
        if pos.manual_override:
            return 0.0, 0.0
        milestones: List[float] = []
        if self._cfg.strategy.exit_mode.upper() == "INR_PROFIT_STAIRCASE" and pos.entry_price > 0 and pos.quantity > 0:
            qty = float(pos.quantity)
            peak_gross = (pos.highest_price - pos.entry_price) * qty
            cfg = self._cfg.strategy
            if peak_gross < cfg.profit_breakeven_inr:
                milestones.append(pos.entry_price + cfg.profit_breakeven_inr / qty)
            elif peak_gross <= cfg.profit_trail_start_inr:
                milestones.append(pos.entry_price + (cfg.profit_trail_start_inr + 0.01) / qty)
            else:
                step_inr = max(1.0, cfg.profit_trail_step_inr)
                next_step = 1 + int((peak_gross - cfg.profit_trail_start_inr) // step_inr)
                milestones.append(pos.entry_price + (cfg.profit_trail_start_inr + next_step * step_inr) / qty)

            if not pos.partial_profit_booked and cfg.partial_tp_trigger_pct > 0:
                milestones.append(pos.entry_price * (1.0 + cfg.partial_tp_trigger_pct / 100.0))
            elif pos.partial_profit_booked and not pos.tp2_profit_booked and cfg.partial_tp2_trigger_pct > 0:
                milestones.append(pos.entry_price * (1.0 + cfg.partial_tp2_trigger_pct / 100.0))

        next_milestone = min(milestones) if milestones else 0.0
        return next_milestone, float(pos.stop_loss)

    def _sync_ws_position_watch(self, pos: Position, token: Optional[int] = None) -> Optional[int]:
        """Register/update live WebSocket peak & milestone bounds for an open position."""
        tok = token or self._pos_id_to_token.get(pos.position_id)
        if not tok or tok <= 0 or not pos.is_open:
            return None
        self._pos_id_to_token[pos.position_id] = tok
        next_m, sl_floor = self._compute_ws_watch_bounds(pos)
        with self._ws_pos_lock:
            prev_peak = float(self._ws_pos_watch.get(tok, {}).get("peak", 0.0))
            self._ws_pos_watch[tok] = {
                "peak": max(prev_peak, float(pos.highest_price)),
                "next_milestone": next_m,
                "sl_floor": sl_floor,
            }
        return tok

    def _unwatch_position_token(self, position_id: str) -> None:
        tok = self._pos_id_to_token.pop(position_id, None)
        if tok:
            with self._ws_pos_lock:
                self._ws_pos_watch.pop(tok, None)

    def _record_closed_position_event(self, pos: Position, exit_price_hint: float, now: datetime) -> None:
        """Persist closure, update risk ledger (for non-override bot trades), log EXIT, and notify."""
        self._unwatch_position_token(pos.position_id)
        self._storage.upsert_position(pos, self._cfg.mode.value)
        if not pos.manual_override:
            self._risk.record_exit(
                pos.realized_pnl,
                pos.exit_reason,
                now,
                open_positions=self._open_positions,
            )
            self._storage.upsert_daily_peak_pnl(
                now.date(),
                self._cfg.mode.value,
                self._risk.peak_realized_pnl_today,
            )
        exit_px = pos.exit_price or exit_price_hint
        override_tag = " [MANUAL OVERRIDE]" if pos.manual_override else ""
        self._log.info(
            "EXIT%s [%s] %s @ %.2f (%s) | Net PnL=INR %.2f",
            override_tag,
            pos.underlying,
            pos.tradingsymbol,
            exit_px,
            pos.exit_reason,
            pos.realized_pnl,
        )
        override_note = (
            "\n(Manual Override — excluded from Bot PnL & Kill-Switch)"
            if pos.manual_override
            else ""
        )
        self._notifier.send(
            f"EXIT {pos.underlying}",
            f"{pos.tradingsymbol} @ {exit_px:.2f} ({pos.exit_reason})\n"
            f"Net PnL: INR {pos.realized_pnl:.2f} | Charges: INR {pos.charges:.2f}"
            f"{override_note}",
        )

    def _notify_order_failure(
        self, pos: Position, action_label: str, order: OrderResult, now: datetime
    ) -> None:
        """Log and rate-limit Telegram alerts when a partial TP or exit SELL is rejected/unfilled."""
        self._log.warning(
            "%s ORDER FAILED [%s] SELL %d %s | status=%s | %s",
            action_label,
            pos.underlying,
            order.quantity,
            pos.tradingsymbol,
            order.status.value,
            order.message,
        )
        key = f"{pos.position_id}:{action_label}:{order.status.value}"
        last_sent = self._order_fail_alert_ts.get(key)
        if last_sent is not None and (now - last_sent).total_seconds() < 60.0:
            return
        self._order_fail_alert_ts[key] = now
        self._notifier.send(
            f"{action_label} REJECTED {pos.underlying}",
            f"SELL {order.quantity} {pos.tradingsymbol} did NOT fill "
            f"({order.status.value}: {order.message}).\nRemaining Qty stays {pos.quantity}.",
        )

    def _on_ws_tick(self, tick: Any) -> None:
        """WebSocket tick listener: tracks open-position peaks & armed ATM/ITM entry triggers."""
        tok = int(getattr(tick, "instrument_token", 0) or 0)
        ltp = float(getattr(tick, "ltp", 0.0) or 0.0)
        if tok <= 0 or ltp <= 0:
            return

        with self._ws_pos_lock:
            watch = self._ws_pos_watch.get(tok)
            if watch is not None:
                if ltp > watch["peak"]:
                    watch["peak"] = ltp
                next_m = watch["next_milestone"]
                sl_floor = watch["sl_floor"]
                if (next_m > 0.0 and ltp >= next_m) or (sl_floor > 0.0 and ltp <= sl_floor):
                    self._trigger_wake_event.set()

        if self._paused or self._broker is None:
            return

        raw_ts = getattr(tick, "timestamp", None)
        if isinstance(raw_ts, datetime):
            tick_now = (
                to_ist(raw_ts).replace(tzinfo=None)
                if raw_ts.tzinfo is not None
                else raw_ts
            )
        else:
            tick_now = self._now_ist()
        ask = float(getattr(tick, "ask", 0.0) or 0.0)

        with self._trigger_lock:
            if self._cfg.strategy.entry_mode.upper() == "MOMENTUM_SPIKE":
                watch = self._ws_spike_watch.get(tok)
                if watch is None:
                    return
                self._strategy.record_option_price(tok, tick_now, ltp)
                sym = str(watch["symbol"])
                skip_until = self._ws_spike_skip_until.get(sym)
                if skip_until is not None and tick_now < skip_until:
                    return
                if not self._can_take_new_entries(tick_now, expiry=watch["expiry"]) or self._should_square_off(tick_now):
                    return
                sig = self._strategy.check_live_spike_tick(
                    watch["spec"],
                    watch["contract"],
                    ltp,
                    float(watch["ema10"]),
                    now=tick_now,
                    ask=ask,
                    spot_price=float(watch["spot"]),
                )
                if sig is not None:
                    est_margin = sig.entry_price * (
                        watch["contract"].lot_size or watch["spec"].lot_size
                    )
                    excess = float(sig.metadata.get("move_pct", 0.0)) - float(
                        sig.metadata.get("required_pct", 0.0)
                    )
                    self._pending_spike_signals.append(
                        (
                            sig,
                            watch["spec"],
                            watch["expiry"],
                            (INDEX_ENTRY_PRIORITY.get(sym, 99), est_margin, -excess),
                        )
                    )
                    self._trigger_wake_event.set()
                return

            matched: Optional[ArmedTrigger] = None
            for triggers in self._armed_triggers.values():
                for trig in triggers:
                    if trig.contract.instrument_token == tok:
                        matched = trig
                        break
                if matched is not None:
                    break

            if matched is None:
                return
            if ltp <= matched.trigger_price or ltp <= matched.opt_vwap:
                return

            opt_forming = self._broker.get_forming_1m_bar(tok)
            opt_forming_vol = opt_forming.volume if opt_forming is not None else 0
            eff_opt_vol = max(matched.last_closed_opt_vol, opt_forming_vol)
            if eff_opt_vol < self._cfg.strategy.option_volume_surge_multiplier * matched.opt_vol_avg:
                return

            fut_forming = self._broker.get_forming_1m_bar(matched.fut_token) if matched.fut_token else None
            fut_forming_vol = fut_forming.volume if fut_forming is not None else 0
            eff_fut_vol = max(matched.last_closed_fut_vol, fut_forming_vol)
            if eff_fut_vol < self._cfg.strategy.futures_volume_surge_multiplier * matched.fut_vol_avg:
                return

            ask = float(getattr(tick, "ask", 0.0) or 0.0)
            fill_hint = ask if ask > 0 else ltp
            self._pending_trigger_hits.append((matched, fill_hint, eff_opt_vol, eff_fut_vol))
            self._trigger_wake_event.set()

    def _execute_signal_entry(
        self,
        signal: TradeSignal,
        spec: UnderlyingSpec,
        now: datetime,
        margin_cap: Optional[float] = None,
    ) -> Optional[float]:
        """Persist signal, run RiskManager, and open position. Returns remaining cycle margin if opened."""
        self._storage.log_signal(signal)
        raw_margin = self._execution.get_available_margin()
        avail_margin = raw_margin if margin_cap is None else min(raw_margin, margin_cap)
        decision = self._risk.evaluate_entry(
            signal, spec, self._open_positions, avail_margin, now
        )
        if not decision.allowed:
            self._log.info(
                "Signal skipped [%s %s]: %s",
                signal.underlying,
                signal.contract.tradingsymbol,
                decision.reason,
            )
            return None

        pos, orders = self._execution.open_position(signal, decision.quantity, now=now)
        self._open_positions.append(pos)
        self._sync_ws_position_watch(pos, signal.contract.instrument_token)
        self._broker.ensure_ws_subscribed([signal.contract.instrument_token])
        self._risk.record_entry(now)
        for ord_res in orders:
            self._storage.log_order(ord_res, self._cfg.mode.value)
        self._storage.upsert_position(pos, self._cfg.mode.value)
        self._log.info(
            "ENTRY [%s] BUY %d %s @ %.2f | SL=%.2f TGT=%.2f | Conf=%.2f (%s)",
            pos.underlying,
            pos.quantity,
            pos.tradingsymbol,
            pos.entry_price,
            pos.stop_loss,
            pos.target,
            signal.confidence,
            signal.reason,
        )
        self._notifier.send(
            f"ENTRY {pos.underlying}",
            f"BUY {pos.quantity} {pos.tradingsymbol} @ {pos.entry_price:.2f}\n"
            f"SL: {pos.stop_loss:.2f} | TGT: {pos.target:.2f}\n"
            f"Reason: {signal.reason}",
        )
        deployed = pos.entry_price * pos.quantity
        return max(0.0, avail_margin - deployed)

    def _clear_ws_spike_watch(self, symbol: str) -> None:
        with self._trigger_lock:
            stale = [
                tok for tok, info in self._ws_spike_watch.items() if info.get("symbol") == symbol
            ]
            for tok in stale:
                self._ws_spike_watch.pop(tok, None)

    def _update_ws_spike_watch(
        self,
        symbol: str,
        spec: UnderlyingSpec,
        snapshot: OptionChainSnapshot,
        candidates: Sequence[Any],
        option_bars_by_token: Dict[int, Sequence[Bar1m]],
    ) -> None:
        tokens_to_sub = [c.instrument_token for c in candidates if c.instrument_token > 0]
        if tokens_to_sub and self._broker is not None:
            self._broker.ensure_ws_subscribed(tokens_to_sub)
        with self._trigger_lock:
            stale = [
                tok for tok, info in self._ws_spike_watch.items() if info.get("symbol") == symbol
            ]
            for tok in stale:
                self._ws_spike_watch.pop(tok, None)
            for cand in candidates:
                obars = option_bars_by_token.get(cand.instrument_token, ())
                if len(obars) < 10:
                    continue
                ema10 = ema_series([b.close for b in obars], 10)[-1]
                self._ws_spike_watch[cand.instrument_token] = {
                    "symbol": symbol,
                    "spec": spec,
                    "contract": cand,
                    "ema10": float(ema10),
                    "expiry": snapshot.expiry,
                    "spot": float(snapshot.spot_price),
                }

    def _process_pending_ws_triggers(self, override_now: Optional[datetime] = None) -> int:
        """Process armed WebSocket trigger hits and instant spike ticks on the main thread."""
        with self._trigger_lock:
            hits = list(self._pending_trigger_hits)
            self._pending_trigger_hits.clear()
            spike_hits = list(self._pending_spike_signals)
            self._pending_spike_signals.clear()
            self._trigger_wake_event.clear()

        if not hits and not spike_hits:
            return 0

        now = self._now_ist(override_now)
        if not self._can_take_new_entries(now) or self._should_square_off(now):
            return 0

        opened = 0
        if spike_hits:
            spike_hits.sort(key=lambda item: item[3])
            cycle_margin_floor: Optional[float] = None
            handled_spike_syms: set[str] = set()
            for sig, spec, expiry, _ in spike_hits:
                sym = sig.underlying
                if sym in handled_spike_syms:
                    continue
                if not self._can_take_new_entries(now, expiry=expiry):
                    continue
                if any(p.underlying == sym for p in self.open_positions):
                    self._clear_ws_spike_watch(sym)
                    continue
                rem_margin = self._execute_signal_entry(
                    sig, spec, now, margin_cap=cycle_margin_floor
                )
                handled_spike_syms.add(sym)
                if rem_margin is not None:
                    opened += 1
                    cycle_margin_floor = rem_margin
                    self._clear_ws_spike_watch(sym)
                else:
                    with self._trigger_lock:
                        self._ws_spike_skip_until[sym] = now + timedelta(seconds=5)

        # Strict ATM priority (priority=0 before priority=1) for STAGE2_MA triggers
        hits.sort(key=lambda item: item[0].priority)
        handled_underlyings: set[str] = set()
        for trigger, fill_hint, eff_opt_vol, eff_fut_vol in hits:
            if trigger.underlying in handled_underlyings:
                continue
            if not self._can_take_new_entries(now, expiry=trigger.contract.expiry):
                continue
            if any(p.underlying == trigger.underlying for p in self.open_positions):
                with self._trigger_lock:
                    self._armed_triggers.pop(trigger.underlying, None)
                continue

            spec = self._cfg.underlying_specs[trigger.underlying]
            signal = self._strategy.build_signal_from_armed_trigger(
                trigger, fill_hint, eff_opt_vol, eff_fut_vol, now=now
            )
            if self._execute_signal_entry(signal, spec, now) is not None:
                opened += 1
                handled_underlyings.add(trigger.underlying)
                with self._trigger_lock:
                    self._armed_triggers.pop(trigger.underlying, None)
        return opened

    def _pause_entries(self) -> str:
        self._paused = True
        self._log.info("New entries PAUSED via Telegram command.")
        return "New entries PAUSED. Existing position SL / Trailing SL / EMA(10) exits remain active."

    def _resume_entries(self) -> str:
        self._paused = False
        self._log.info("New entries RESUMED via Telegram command.")
        return "New entries RESUMED."

    def _squareoff_all_telegram(self) -> str:
        active = list(self.open_positions)
        if not active:
            return "No open positions to square off."
        assert self._broker is not None
        now = self._now_ist()
        lines: List[str] = []
        for pos in active:
            ltp = self._broker.get_quote_ltp(pos.exchange, pos.tradingsymbol)
            order = self._execution.close_position(pos, ltp, "TELEGRAM_SQUAREOFF", now=now)
            self._storage.log_order(order, self._cfg.mode.value)
            if not pos.is_open:
                self._record_closed_position_event(pos, ltp, now)
                lines.append(
                    f"Closed {pos.tradingsymbol} @ {pos.exit_price or ltp:.2f} | Net PnL: INR {pos.realized_pnl:.2f}"
                )
            else:
                lines.append(
                    f"Failed closing {pos.tradingsymbol} ({order.status.value}: {order.message})"
                )
        self._open_positions = [p for p in self._open_positions if p.is_open]
        return "\n".join(lines)

    def _refresh_kite_token_from_request(self, request_token: str) -> str:
        if not self._cfg.kite_api_key or not self._cfg.kite_api_secret:
            raise ValueError("KITE_API_KEY and KITE_API_SECRET must be set in .env")
        new_access_token = KiteConnectClient.exchange_request_token(
            self._cfg.kite_api_key, self._cfg.kite_api_secret, request_token
        )
        new_broker = KiteConnectClient(
            api_key=self._cfg.kite_api_key,
            access_token=new_access_token,
            cache_dir=self._cfg.instruments_cache_dir,
            enable_websocket=self._cfg.enable_websocket,
        )
        new_broker.validate_session()
        margin = new_broker.get_available_margin()

        old_broker = self._broker
        self._broker = new_broker
        self._broker.set_ws_tick_callback(self._on_ws_tick)
        if hasattr(self, "_execution"):
            self._execution = ExecutionEngine(self._cfg, self._broker)
        if old_broker is not None:
            old_broker.close()

        if self._env_path is not None:
            update_env_key(self._env_path, "KITE_ACCESS_TOKEN", new_access_token)

        self._token_refreshed_date = datetime.now(IST).date()
        self._auth_blocked_today = False
        self._log.info("Kite access token refreshed via Telegram (margin=INR %.2f)", margin)
        return f"Kite session verified! Available Margin: INR {margin:.2f}"

    def _init_live_broker(self, access_token: str, wait_for_auth: bool) -> None:
        if access_token:
            try:
                client = KiteConnectClient(
                    api_key=self._cfg.kite_api_key,
                    access_token=access_token,
                    cache_dir=self._cfg.instruments_cache_dir,
                    enable_websocket=self._cfg.enable_websocket,
                )
                client.validate_session()
                self._broker = client
                self._token_refreshed_date = datetime.now(IST).date()
                return
            except Exception as exc:
                self._log.warning("Existing Kite session invalid/expired: %s", exc)
                last_err = str(exc)
        else:
            last_err = "KITE_ACCESS_TOKEN is empty."

        if not wait_for_auth or self._tg_handler is None or not self._tg_handler.enabled:
            self._notifier.send("OPTION-BOT AUTH ERROR", last_err)
            raise RuntimeError(last_err)

        login_url = self._get_login_url()
        self._log.info("Waiting for daily Kite token refresh via Telegram...")
        self._notifier.send(
            "ZERODHA LOGIN REQUIRED",
            f"{last_err}\n\n1. Tap to log in:\n{login_url}\n\n"
            "2. Copy the FULL redirect URL from your browser and paste it directly in this chat.",
        )
        while self._broker is None:
            self._tg_handler.process_updates(timeout_seconds=5)

    @property
    def open_positions(self) -> List[Position]:
        return [p for p in self._open_positions if p.is_open]

    def close(self) -> None:
        try:
            self._broker.close()
        finally:
            self._storage.close()

    def _now_ist(self, override_now: Optional[datetime] = None) -> datetime:
        if override_now is not None:
            return override_now
        return datetime.now(IST).replace(tzinfo=None)

    def _is_market_open_for_session(self, now: datetime) -> bool:
        if not self._cfg.respect_market_hours:
            return True
        if now.weekday() >= 5:
            return False
        cur_t = now.time()
        return self._cfg.market_open_time <= cur_t <= self._cfg.square_off_time

    def _can_take_new_entries(self, now: datetime, expiry: Optional[date] = None) -> bool:
        if self._paused:
            return False
        if not self._cfg.respect_market_hours:
            return True
        cur_t = now.time()
        cutoff = self._cfg.no_new_entry_after
        if expiry is not None and expiry == now.date():
            cutoff = min(cutoff, self._cfg.expiry_day_no_new_entry_after)
        return self._cfg.market_open_time <= cur_t <= cutoff

    def _maybe_send_morning_login_prompt(self, now: datetime) -> None:
        if (
            self._cfg.use_simulated_feed
            or self._tg_handler is None
            or not self._tg_handler.enabled
            or now.weekday() >= 5
            or now.time() < time(8, 45)
            or now.time() >= self._cfg.square_off_time
            or self._token_refreshed_date == now.date()
            or self._morning_login_prompted_date == now.date()
        ):
            return
        # Check if existing Kite session is already valid (e.g. manually updated before 08:45)
        if self._broker is not None:
            try:
                if self._broker.validate_session():
                    self._token_refreshed_date = now.date()
                    self._auth_blocked_today = False
                    return
                self._auth_blocked_today = True
            except Exception:
                self._auth_blocked_today = True
        try:
            url = self._get_login_url()
            self._notifier.send(
                f"MORNING LOGIN {now.date().isoformat()}",
                f"Daily Zerodha token refresh needed before 09:15 IST.\n\n1. Tap to log in:\n{url}\n\n"
                "2. Paste the FULL redirect URL right back in this chat.",
            )
            self._morning_login_prompted_date = now.date()
        except Exception as exc:
            self._log.warning("Failed to send morning login prompt: %s", exc)

    def _maybe_send_eod_summary(self, now: datetime) -> None:
        if (
            now.weekday() >= 5
            or self._eod_summary_sent_date == now.date()
            or self.open_positions
            or not (self._cfg.eod_report_time <= now.time() <= time(16, 15))
        ):
            return
        daily = self._storage.get_daily_summary(now.date(), self._cfg.mode.value)
        manual_line = ""
        if daily["manual_trades_closed"] > 0 or daily["manual_realized_pnl"] != 0.0:
            manual_line = (
                f"\nManual Override PnL (Separate, Excl. from Bot/Kill-Switch): "
                f"INR {daily['manual_realized_pnl']:.2f} "
                f"({daily['manual_trades_closed']} closed | Charges: INR {daily['manual_charges']:.2f})"
            )
        self._notifier.send(
            f"EOD SUMMARY {now.date().isoformat()}",
            f"Mode: {self._cfg.mode.value} ({self._cfg.product.value})\n"
            f"All Positions Closed: Confirmed (0 open)\n"
            f"Bot Trades: {daily['trades_opened']} opened / {daily['trades_closed']} closed\n"
            f"Bot Realized PnL: INR {daily['realized_pnl']:.2f}\n"
            f"Bot Charges: INR {daily['total_charges']:.2f}"
            f"{manual_line}",
        )
        self._eod_summary_sent_date = now.date()

    def _maybe_send_kill_switch_alert(self, now: datetime) -> None:
        if (
            self._kill_switch_alert_sent_date == now.date()
            or not self._risk.is_kill_switch_triggered(self._open_positions)
        ):
            return
        self._kill_switch_alert_sent_date = now.date()
        daily_pnl = self._risk.total_daily_pnl(self._open_positions)
        peak = self._risk.peak_realized_pnl_today
        floor = self._risk.kill_switch_floor_inr
        self._log.warning(
            "DAILY KILL-SWITCH TRIGGERED | DailyPnL=INR %.2f | RealizedPeak=INR %.2f | Floor=INR %.2f",
            daily_pnl,
            peak,
            floor,
        )
        self._notifier.send(
            "DAILY KILL-SWITCH TRIGGERED",
            f"Rolling kill-switch reached for {now.date().isoformat()}.\n"
            f"Bot Daily PnL: INR {daily_pnl:.2f}\n"
            f"Realized Peak: INR {peak:.2f} | Floor: INR {floor:.2f}\n"
            f"New bot entries are HALTED for the rest of today.",
        )

    def _should_square_off(self, now: datetime) -> bool:
        if not self._cfg.respect_market_hours:
            return False
        return now.time() >= self._cfg.square_off_time

    def _refresh_ob_context(
        self,
        symbol: str,
        spec: UnderlyingSpec,
        snapshot: OptionChainSnapshot,
        now: datetime,
        is_override_now: bool,
    ) -> Optional[Dict[str, Any]]:
        ob_engine = self._ob_engines.get(symbol)
        if ob_engine is None or self._broker is None:
            return None

        now_ist = to_ist(now)
        cur_bucket = floor_5m(now_ist)
        prev_bucket = self._last_ob_bucket.get(symbol)
        should_refresh = prev_bucket is None or (
            cur_bucket > prev_bucket
            and (is_override_now or (now_ist - cur_bucket).total_seconds() >= 2.0)
        )

        if should_refresh:
            try:
                fut_tok: Optional[int] = None
                fut_exch = spec.fo_exchange
                fut_tsym = ""
                if hasattr(self._broker, "resolve_active_futures_row"):
                    fut_row = self._broker.resolve_active_futures_row(  # type: ignore[attr-defined]
                        spec,
                        now_ist=now_ist,
                        rollover_on_expiry=self._cfg.volumetric_ob.rollover_on_expiry,
                        rollover_cutoff=self._cfg.volumetric_ob.rollover_time_ist,
                        rollover_by_volume=self._cfg.volumetric_ob.rollover_by_volume,
                    )
                    fut_tok = int(fut_row["instrument_token"])
                    fut_tsym = str(fut_row["tradingsymbol"])
                elif snapshot.futures is not None:
                    fut_tok = snapshot.futures.instrument_token
                    fut_exch = snapshot.futures.exchange
                    fut_tsym = snapshot.futures.tradingsymbol

                spot_tok = self._broker.get_spot_instrument_token(spec.spot_symbol)
                if fut_tok is not None and spot_tok is not None:
                    spot_5m = self._broker.get_5m_bars(
                        spot_tok,
                        "NSE",
                        spec.spot_symbol,
                        lookback_days=self._cfg.volumetric_ob.lookback_days,
                        now_ist=now_ist,
                        force_refresh=(prev_bucket is not None),
                    )
                    fut_5m = self._broker.get_5m_bars(
                        fut_tok,
                        fut_exch,
                        fut_tsym,
                        lookback_days=self._cfg.volumetric_ob.lookback_days,
                        now_ist=now_ist,
                        force_refresh=(prev_bucket is not None),
                    )
                    if spot_5m and fut_5m:
                        ob_engine.update(
                            spot_5m,
                            fut_5m,
                            futures_symbol=fut_tsym,
                            now_ist=now_ist,
                        )
                    self._last_ob_bucket[symbol] = cur_bucket
            except Exception as exc:
                self._log.warning(
                    "Volumetric OB refresh failed for %s (fail-%s): %s",
                    symbol,
                    self._cfg.volumetric_ob.fail_mode,
                    exc,
                )

        return ob_engine.get_context(snapshot.spot_price, now_ist=now_ist)

    def run_cycle(self, override_now: Optional[datetime] = None) -> CycleReport:
        now = self._now_ist(override_now)
        self._risk.reset_if_new_day(now)
        self._maybe_send_morning_login_prompt(now)

        signals_generated = 0
        orders_opened = 0
        orders_closed = 0

        if self._auth_blocked_today or (
            not self._is_market_open_for_session(now) and not self._open_positions
        ):
            self._maybe_send_kill_switch_alert(now)
            self._maybe_send_eod_summary(now)
            self._log.debug("Skipping scan (%s; auth_blocked=%s).", now.strftime("%H:%M:%S"), self._auth_blocked_today)
            return CycleReport(
                timestamp=now,
                underlyings_scanned=0,
                signals_generated=0,
                orders_opened=0,
                orders_closed=0,
                open_positions=len(self.open_positions),
                daily_pnl=round(self._risk.total_daily_pnl(self._open_positions), 2),
                kill_switch_active=self._risk.is_kill_switch_triggered(self._open_positions),
            )

        # Reconcile live broker positions first (safe against expired/cancelled SL order errors)
        prev_override_ids = {p.position_id for p in self._open_positions if p.manual_override}
        try:
            reconciled = self._execution.reconcile_live_positions(self._open_positions, now=now)
        except Exception as exc:
            self._log.warning("Position reconciliation warning: %s", exc)
            reconciled = []
        for closed_pos in reconciled:
            self._record_closed_position_event(closed_pos, closed_pos.current_price, now)
            orders_closed += 1
        self._open_positions = [p for p in self._open_positions if p.is_open]
        for pos in self._open_positions:
            if pos.manual_override and pos.position_id not in prev_override_ids:
                self._storage.upsert_position(pos, self._cfg.mode.value)
                self._sync_ws_position_watch(pos)
                self._log.info(
                    "MANUAL OVERRIDE [%s] %s | Broker SL removed externally; bot will NOT re-place SL or auto-exit on SL/TP.",
                    pos.underlying,
                    pos.tradingsymbol,
                )
                self._notifier.send(
                    f"MANUAL OVERRIDE {pos.underlying}",
                    f"Broker SL removed externally for {pos.tradingsymbol}.\n"
                    f"Bot will NOT re-add SL or auto-exit on SL/TP until exited manually or EOD.",
                )

        scanned = 0
        cycle_margin_floor: Optional[float] = None
        ordered_underlyings = sorted(
            self._cfg.underlyings, key=lambda s: INDEX_ENTRY_PRIORITY.get(s, 99)
        )
        for symbol in ordered_underlyings:
            spec = self._cfg.underlying_specs[symbol]
            try:
                spot_range = self._cfg.strategy.spot_strike_range_by_underlying.get(symbol, 0.0)
                strikes_needed = self._cfg.strategy.chain_strikes_each_side
                if spot_range > 0 and spec.strike_step > 0:
                    strikes_needed = max(strikes_needed, int(math.ceil(spot_range / spec.strike_step)) + 1)
                snapshot = self._broker.get_weekly_option_chain(
                    spec, strikes_each_side=strikes_needed
                )
                scanned += 1
                metrics = self._analyzer.compute_metrics(snapshot)
                self._storage.log_chain_metrics(metrics, now)

                # Fetch 1m Futures + OB context only when STAGE2_MA entry mode is enabled
                fut_bars: List[Bar1m] = []
                ob_context: Optional[Dict[str, Any]] = None
                is_spike_mode = self._cfg.strategy.entry_mode.upper() == "MOMENTUM_SPIKE"
                if not is_spike_mode:
                    if snapshot.futures is not None:
                        fut_bars = self._broker.get_1m_bars(
                            snapshot.futures.instrument_token,
                            snapshot.futures.exchange,
                            snapshot.futures.tradingsymbol,
                            lookback_bars=240,
                        )
                        self._storage.upsert_candles_1m(
                            snapshot.futures.tradingsymbol,
                            snapshot.futures.exchange,
                            "FUTURES",
                            fut_bars[-5:],
                        )

                self._log.info(
                    "[%s] Spot=%.2f Fut=%.2f ATM=%.0f Exp=%s PCR=%.2f MaxPain=%.0f Res=%.0f Sup=%.0f",
                    symbol,
                    snapshot.spot_price,
                    snapshot.futures_price,
                    snapshot.atm_strike,
                    snapshot.expiry.isoformat(),
                    metrics.pcr_oi,
                    metrics.max_pain_strike,
                    metrics.resistance_strike,
                    metrics.support_strike,
                )

                if not is_spike_mode:
                    ob_context = self._refresh_ob_context(
                        symbol, spec, snapshot, now, is_override_now=(override_now is not None)
                    )

                # Manage open positions for this underlying first
                for pos in list(self.open_positions):
                    if pos.underlying != symbol:
                        continue
                    quote = snapshot.get_quote(pos.strike, pos.option_type)
                    ltp = (
                        quote.ltp
                        if quote is not None
                        else self._broker.get_quote_ltp(pos.exchange, pos.tradingsymbol)
                    )
                    pos_opt_bars: Sequence[Bar1m] = []
                    tok = self._sync_ws_position_watch(
                        pos, quote.instrument_token if quote is not None else None
                    )
                    if tok is not None:
                        self._broker.ensure_ws_subscribed([tok])
                        with self._ws_pos_lock:
                            watch = self._ws_pos_watch.get(tok)
                            if watch is not None and watch["peak"] > pos.highest_price:
                                pos.highest_price = watch["peak"]
                        pos_opt_bars = self._broker.get_1m_bars(
                            tok,
                            pos.exchange,
                            pos.tradingsymbol,
                            lookback_bars=60,
                        )
                        forming_bar = self._broker.get_forming_1m_bar(tok)
                        opened_min = pos.opened_at.replace(second=0, microsecond=0)
                        now_min = now.replace(second=0, microsecond=0)
                        if (
                            forming_bar is not None
                            and opened_min < forming_bar.timestamp.replace(second=0, microsecond=0) <= now_min
                            and forming_bar.high > pos.highest_price
                        ):
                            pos.highest_price = forming_bar.high
                    opened_min = pos.opened_at.replace(second=0, microsecond=0)
                    now_min = now.replace(second=0, microsecond=0)
                    for bar in pos_opt_bars:
                        bar_min = bar.timestamp.replace(second=0, microsecond=0)
                        if opened_min < bar_min <= now_min and bar.high > pos.highest_price:
                            pos.highest_price = bar.high

                    prev_sl = pos.stop_loss
                    exit_reason: Optional[str] = None
                    if self._should_square_off(now):
                        exit_reason = "EOD_SQUARE_OFF"
                    elif not pos.manual_override and self._risk.is_kill_switch_triggered(self._open_positions):
                        exit_reason = "DAILY_KILL_SWITCH"
                    elif pos.manual_override:
                        pos.current_price = ltp
                        if ltp > pos.highest_price:
                            pos.highest_price = ltp
                    else:
                        exit_reason = self._strategy.check_exit(pos, ltp, pos_opt_bars)

                    if exit_reason:
                        order = self._execution.close_position(pos, ltp, exit_reason, now=now)
                        self._storage.log_order(order, self._cfg.mode.value)
                        if not pos.is_open:
                            self._record_closed_position_event(pos, ltp, now)
                            orders_closed += 1
                        else:
                            self._notify_order_failure(pos, exit_reason, order, now)
                    elif pos.manual_override:
                        self._sync_ws_position_watch(pos, tok)
                        self._storage.upsert_position(pos, self._cfg.mode.value)
                    else:
                        for tp_stage, tp_label, tp_fn in (
                            (1, "TP1", self._strategy.check_partial_tp),
                            (2, "TP2", self._strategy.check_partial_tp2),
                        ):
                            tp_qty = tp_fn(pos, ltp)
                            if not tp_qty:
                                continue
                            tp_ord, net_tp = self._execution.partial_close_position(
                                pos, tp_qty, ltp, f"{tp_label}_PARTIAL_BOOK", now=now
                            )
                            self._storage.log_order(tp_ord, self._cfg.mode.value)
                            if not pos.is_open:
                                self._record_closed_position_event(pos, pos.current_price, now)
                                orders_closed += 1
                                break
                            if tp_ord.status != OrderStatus.COMPLETE:
                                self._notify_order_failure(pos, tp_label, tp_ord, now)
                                break
                            if tp_stage == 1:
                                pos.partial_profit_booked = True
                            else:
                                pos.tp2_profit_booked = True
                            self._risk.sync_realized_peak(self._open_positions, now)
                            self._storage.upsert_daily_peak_pnl(
                                now.date(),
                                self._cfg.mode.value,
                                self._risk.peak_realized_pnl_today,
                            )
                            self._log.info(
                                "%s PARTIAL [%s] SELL %d %s @ %.2f | RemQty=%d | PartialNet=INR %.2f",
                                tp_label,
                                pos.underlying,
                                tp_qty,
                                pos.tradingsymbol,
                                tp_ord.average_price,
                                pos.quantity,
                                net_tp,
                            )
                            self._notifier.send(
                                f"{tp_label} PARTIAL {pos.underlying}",
                                f"Booked {tp_qty} {pos.tradingsymbol} @ {tp_ord.average_price:.2f}\n"
                                f"Remaining Qty: {pos.quantity} | Net: INR {net_tp:.2f}",
                            )

                        ob_engine = self._ob_engines.get(symbol)
                        if not is_spike_mode and ob_engine is not None and ob_context is not None:
                            try:
                                is_overnight_chk = (
                                    now.time() >= self._cfg.no_new_entry_after
                                    and pos.expiry > now.date()
                                )
                                advice = self._strategy.evaluate_ob_position_management(
                                    pos,
                                    ob_engine,
                                    ob_context,
                                    is_overnight_check=is_overnight_chk,
                                )
                                if advice.get("should_partial_book") and pos.lot_size > 0:
                                    half_lots = max(1, (pos.quantity // pos.lot_size) // 2)
                                    sell_qty = min(pos.quantity - pos.lot_size, half_lots * pos.lot_size)
                                    if sell_qty > 0:
                                        part_ord, _ = self._execution.partial_close_position(
                                            pos,
                                            sell_qty,
                                            ltp,
                                            "OB_OPPOSING_PARTIAL_BOOK",
                                            now=now,
                                        )
                                        self._storage.log_order(part_ord, self._cfg.mode.value)
                                        if part_ord.status == OrderStatus.COMPLETE and pos.is_open:
                                            pos.partial_profit_booked = True
                                            self._risk.sync_realized_peak(self._open_positions, now)
                                            self._storage.upsert_daily_peak_pnl(
                                                now.date(),
                                                self._cfg.mode.value,
                                                self._risk.peak_realized_pnl_today,
                                            )
                                if (
                                    advice.get("should_partial_book")
                                    or advice.get("tighten_trailing_sl")
                                    or advice.get("overnight_hold_warning")
                                    or advice.get("shadow_would_partial_book")
                                    or advice.get("shadow_overnight_warning")
                                ):
                                    self._log.info("OB_POSITION_ADVICE %s", json.dumps(advice, sort_keys=True))
                            except Exception as exc:
                                self._log.warning("OB position management warning (%s): %s", pos.tradingsymbol, exc)

                        crossed_breakeven = prev_sl < pos.entry_price <= pos.stop_loss
                        if pos.stop_loss > prev_sl and (crossed_breakeven or (pos.stop_loss - prev_sl) >= 0.25):
                            self._execution.sync_trailing_sl_with_broker(pos, prev_sl)
                            self._notifier.send(
                                f"TRAILING SL {pos.underlying}",
                                f"{pos.tradingsymbol}\nLTP: {ltp:.2f} | High: {pos.highest_price:.2f} | New SL: {pos.stop_loss:.2f}",
                            )
                        self._sync_ws_position_watch(pos, tok)
                        self._storage.upsert_position(pos, self._cfg.mode.value)

                self._open_positions = [p for p in self._open_positions if p.is_open]

                if not self._can_take_new_entries(now, expiry=snapshot.expiry) or any(
                    p.underlying == symbol for p in self.open_positions
                ):
                    with self._trigger_lock:
                        self._armed_triggers.pop(symbol, None)
                    self._clear_ws_spike_watch(symbol)
                    if (
                        snapshot.expiry == now.date()
                        and now.time() > self._cfg.expiry_day_no_new_entry_after
                        and not any(p.underlying == symbol for p in self.open_positions)
                        and now.second < self._cfg.poll_interval_seconds
                    ):
                        self._log.info(
                            "[%s] Skipping new entry (Expiry day %s: no new entries after %s)",
                            symbol,
                            snapshot.expiry.isoformat(),
                            self._cfg.expiry_day_no_new_entry_after.strftime("%H:%M"),
                        )
                    continue

                if (
                    self._cfg.strategy.expiry_filter_enabled
                    and not is_expiry_or_minus_one_day(now.date(), snapshot.expiry)
                ):
                    with self._trigger_lock:
                        self._armed_triggers.pop(symbol, None)
                    self._clear_ws_spike_watch(symbol)
                    if now.second < self._cfg.poll_interval_seconds:
                        self._log.info(
                            "[%s] Skipping entry scan (Exp=%s; trading Expiry & Expiry-1 only)",
                            symbol,
                            snapshot.expiry.isoformat(),
                        )
                    continue

                if is_spike_mode:
                    candidates = self._analyzer.select_spot_range_spike_candidates(
                        snapshot, spec, self._cfg.strategy
                    )
                    option_bars_by_token = {}
                    live_ltp_by_token = {}
                    for cand in candidates:
                        obars = self._broker.get_1m_bars(
                            cand.instrument_token,
                            cand.exchange,
                            cand.tradingsymbol,
                            lookback_bars=60,
                        )
                        option_bars_by_token[cand.instrument_token] = obars
                        self._storage.upsert_candles_1m(
                            cand.tradingsymbol, cand.exchange, "OPTION", obars[-5:]
                        )
                        ws_tick = self._broker.get_fresh_ws_tick(cand.instrument_token)
                        live_px = (
                            float(ws_tick.ltp)
                            if (ws_tick is not None and getattr(ws_tick, "ltp", 0.0) > 0)
                            else float(cand.ltp)
                        )
                        if ws_tick is not None and getattr(ws_tick, "ltp", 0.0) > 0:
                            live_ltp_by_token[cand.instrument_token] = live_px
                        self._strategy.record_option_price(cand.instrument_token, now, live_px)

                    self._update_ws_spike_watch(
                        symbol, spec, snapshot, candidates, option_bars_by_token
                    )
                    signal = self._strategy.evaluate_momentum_spike(
                        spec,
                        snapshot,
                        candidates,
                        option_bars_by_token,
                        now=now,
                        live_ltp_by_token=live_ltp_by_token,
                    )
                    if signal is None:
                        if self._strategy.last_diagnostic:
                            self._log.info("[%s] No signal | %s", symbol, self._strategy.last_diagnostic)
                        continue
                else:
                    # Fetch 1m bars for ATM and 1-step ITM candidate strikes
                    option_bars_by_token = {}
                    forming_opt_vol_by_token: Dict[int, int] = {}
                    live_ltp_by_token = {}
                    for opt_type in (OptionType.CE, OptionType.PE):
                        candidates = self._analyzer.select_candidate_contracts(
                            snapshot, spec, opt_type, self._cfg.strategy
                        )
                        for cand in candidates:
                            obars = self._broker.get_1m_bars(
                                cand.instrument_token,
                                cand.exchange,
                                cand.tradingsymbol,
                                lookback_bars=240,
                            )
                            option_bars_by_token[cand.instrument_token] = obars
                            self._storage.upsert_candles_1m(
                                cand.tradingsymbol, cand.exchange, "OPTION", obars[-5:]
                            )
                            opt_form = self._broker.get_forming_1m_bar(cand.instrument_token)
                            if opt_form is not None:
                                forming_opt_vol_by_token[cand.instrument_token] = opt_form.volume
                            ws_tick = self._broker.get_fresh_ws_tick(cand.instrument_token)
                            if ws_tick is not None and getattr(ws_tick, "ltp", 0.0) > 0:
                                live_ltp_by_token[cand.instrument_token] = float(ws_tick.ltp)

                    fut_form = (
                        self._broker.get_forming_1m_bar(snapshot.futures.instrument_token)
                        if snapshot.futures is not None
                        else None
                    )
                    forming_fut_vol = fut_form.volume if fut_form is not None else 0

                    signal = self._strategy.evaluate(
                        spec,
                        fut_bars,
                        snapshot,
                        option_bars_by_token,
                        ob_context=ob_context,
                        ob_engine=self._ob_engines.get(symbol),
                        forming_fut_vol=forming_fut_vol,
                        forming_opt_vol_by_token=forming_opt_vol_by_token,
                        live_ltp_by_token=live_ltp_by_token,
                    )
                    if self._strategy.last_ob_decision is not None:
                        self._log.info(
                            "OB_DECISION %s",
                            json.dumps(self._strategy.last_ob_decision, sort_keys=True),
                        )
                    if signal is None:
                        armed = self._strategy.prepare_armed_triggers(
                            spec,
                            fut_bars,
                            snapshot,
                            option_bars_by_token,
                            ob_context=ob_context,
                            ob_engine=self._ob_engines.get(symbol),
                            now=now,
                        )
                        with self._trigger_lock:
                            if armed:
                                self._armed_triggers[symbol] = armed
                            else:
                                self._armed_triggers.pop(symbol, None)
                        if armed:
                            tokens = [t.contract.instrument_token for t in armed]
                            if snapshot.futures is not None:
                                tokens.append(snapshot.futures.instrument_token)
                            self._broker.ensure_ws_subscribed(tokens)
                            trig_desc = ", ".join(
                                f"{t.contract.tradingsymbol}>={t.trigger_price:.2f}({t.top_ma_label})"
                                for t in armed
                            )
                            self._log.info("[%s] Armed triggers | %s", symbol, trig_desc)
                        elif self._strategy.last_diagnostic:
                            self._log.info("[%s] No signal | %s", symbol, self._strategy.last_diagnostic)
                        continue

                with self._trigger_lock:
                    self._armed_triggers.pop(symbol, None)
                signals_generated += 1
                rem_margin = self._execute_signal_entry(
                    signal, spec, now, margin_cap=cycle_margin_floor
                )
                if rem_margin is not None:
                    orders_opened += 1
                    cycle_margin_floor = rem_margin
                    self._clear_ws_spike_watch(symbol)

            except Exception as exc:
                self._log.exception("Cycle error for %s: %s", symbol, exc)
                if exc.__class__.__name__ == "TokenException" or "invalid or has expired" in str(exc).lower():
                    self._auth_blocked_today = True
                    self._morning_login_prompted_date = None
                    self._maybe_send_morning_login_prompt(now)
                else:
                    self._notifier.send(f"ERROR {symbol}", str(exc))

        self._maybe_send_kill_switch_alert(now)
        self._maybe_send_eod_summary(now)
        return CycleReport(
            timestamp=now,
            underlyings_scanned=scanned,
            signals_generated=signals_generated,
            orders_opened=orders_opened,
            orders_closed=orders_closed,
            open_positions=len(self.open_positions),
            daily_pnl=round(self._risk.total_daily_pnl(self._open_positions), 2),
            kill_switch_active=self._risk.is_kill_switch_triggered(self._open_positions),
        )

    def run_forever(self, max_cycles: Optional[int] = None) -> List[CycleReport]:
        reports: List[CycleReport] = []
        cycles = 0
        try:
            while max_cycles is None or cycles < max_cycles:
                if self._tg_handler is not None and self._tg_handler.enabled:
                    self._tg_handler.process_updates(timeout_seconds=0)
                report = self.run_cycle()
                cycles += 1
                if max_cycles is not None:
                    reports.append(report)
                    if cycles >= max_cycles:
                        break
                    if report.kill_switch_active and not self.open_positions:
                        self._log.warning("Kill-switch active and no open positions; stopping bot.")
                        break
                woke = self._trigger_wake_event.wait(timeout=self._cfg.poll_interval_seconds)
                if woke:
                    self._process_pending_ws_triggers()
        except KeyboardInterrupt:
            self._log.info("Shutting down bot on keyboard interrupt.")
        return reports
