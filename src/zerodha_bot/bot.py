"""Main trading bot orchestrator."""

from __future__ import annotations

import logging
import time as time_mod
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from .config import BotConfig
from .execution import ExecutionEngine
from .kite_adapter import BrokerClient, KiteConnectClient, SimulatedMarketFeed
from .models import Bar1m, BotMode, OptionType, Position
from .notifier import Notifier, NullNotifier, TelegramNotifier
from .option_chain import OptionChainAnalyzer
from .risk import RiskManager
from .storage import BotStorage
from .strategy import OptionBuyingStrategy
from .telegram_control import TelegramCommandHandler, update_env_key

IST = ZoneInfo("Asia/Kolkata")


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
        self._risk.restore_daily_state(daily["trades_opened"], daily["realized_pnl"])
        self._paused: bool = False
        self._eod_summary_sent_date: Optional[date] = None
        self._morning_login_prompted_date: Optional[date] = None
        self._token_refreshed_date: Optional[date] = None
        self._auth_blocked_today: bool = False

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
            for p in self.open_positions
        ]
        pos_block = "\n".join(open_lines) if open_lines else "None"
        state = "PAUSED" if self._paused else "ACTIVE"
        return (
            f"State: {state} | Mode: {self._cfg.mode.value} ({self._cfg.product.value})\n"
            f"Trades Today: {daily['trades_opened']} opened / {daily['trades_closed']} closed\n"
            f"Realized PnL: INR {daily['realized_pnl']:.2f} (Charges: INR {daily['total_charges']:.2f})\n"
            f"Total Daily PnL: INR {self._risk.total_daily_pnl(self._open_positions):.2f}\n"
            f"Open Positions:\n{pos_block}"
        )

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
            self._storage.upsert_position(pos, self._cfg.mode.value)
            self._risk.record_exit(pos.realized_pnl, "TELEGRAM_SQUAREOFF", now)
            lines.append(
                f"Closed {pos.tradingsymbol} @ {pos.exit_price or ltp:.2f} | Net PnL: INR {pos.realized_pnl:.2f}"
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

    def _can_take_new_entries(self, now: datetime) -> bool:
        if self._paused:
            return False
        if not self._cfg.respect_market_hours:
            return True
        cur_t = now.time()
        return self._cfg.market_open_time <= cur_t <= self._cfg.no_new_entry_after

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
                f"Daily Zerodha token refresh needed before 09:20 IST.\n\n1. Tap to log in:\n{url}\n\n"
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
        self._notifier.send(
            f"EOD SUMMARY {now.date().isoformat()}",
            f"Mode: {self._cfg.mode.value} ({self._cfg.product.value})\n"
            f"All Positions Closed: Confirmed (0 open)\n"
            f"Trades: {daily['trades_opened']} opened / {daily['trades_closed']} closed\n"
            f"Realized PnL: INR {daily['realized_pnl']:.2f}\n"
            f"Total Charges: INR {daily['total_charges']:.2f}",
        )
        self._eod_summary_sent_date = now.date()

    def _should_square_off(self, now: datetime) -> bool:
        if not self._cfg.respect_market_hours:
            return False
        return now.time() >= self._cfg.square_off_time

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

        # Reconcile live broker positions first
        reconciled = self._execution.reconcile_live_positions(self._open_positions, now=now)
        for closed_pos in reconciled:
            self._storage.upsert_position(closed_pos, self._cfg.mode.value)
            self._risk.record_exit(closed_pos.realized_pnl, closed_pos.exit_reason, now)
            orders_closed += 1
        self._open_positions = [p for p in self._open_positions if p.is_open]

        scanned = 0
        for symbol in self._cfg.underlyings:
            spec = self._cfg.underlying_specs[symbol]
            try:
                snapshot = self._broker.get_weekly_option_chain(
                    spec, strikes_each_side=self._cfg.strategy.chain_strikes_each_side
                )
                scanned += 1
                metrics = self._analyzer.compute_metrics(snapshot)
                self._storage.log_chain_metrics(metrics, now)

                # Fetch 1m bars for Nearest Futures
                fut_bars: List[Bar1m] = []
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
                    if quote is not None:
                        pos_opt_bars = self._broker.get_1m_bars(
                            quote.instrument_token,
                            quote.exchange,
                            quote.tradingsymbol,
                            lookback_bars=60,
                        )

                    prev_sl = pos.stop_loss
                    exit_reason: Optional[str] = None
                    if self._should_square_off(now):
                        exit_reason = "EOD_SQUARE_OFF"
                    elif self._risk.is_kill_switch_triggered(self._open_positions):
                        exit_reason = "DAILY_KILL_SWITCH"
                    else:
                        exit_reason = self._strategy.check_exit(pos, ltp, pos_opt_bars)

                    if exit_reason:
                        order = self._execution.close_position(pos, ltp, exit_reason, now=now)
                        self._storage.log_order(order, self._cfg.mode.value)
                        self._storage.upsert_position(pos, self._cfg.mode.value)
                        self._risk.record_exit(pos.realized_pnl, exit_reason, now)
                        orders_closed += 1
                        self._log.info(
                            "EXIT [%s] %s @ %.2f (%s) | Net PnL=INR %.2f",
                            pos.underlying,
                            pos.tradingsymbol,
                            pos.exit_price or ltp,
                            exit_reason,
                            pos.realized_pnl,
                        )
                        self._notifier.send(
                            f"EXIT {pos.underlying}",
                            f"{pos.tradingsymbol} @ {pos.exit_price or ltp:.2f} ({exit_reason})\n"
                            f"Net PnL: INR {pos.realized_pnl:.2f} | Charges: INR {pos.charges:.2f}",
                        )
                    else:
                        if pos.stop_loss > prev_sl:
                            self._execution.sync_trailing_sl_with_broker(pos, prev_sl)
                            self._notifier.send(
                                f"TRAILING SL {pos.underlying}",
                                f"{pos.tradingsymbol}\nLTP: {ltp:.2f} | High: {pos.highest_price:.2f} | New SL: {pos.stop_loss:.2f}",
                            )
                        self._storage.upsert_position(pos, self._cfg.mode.value)

                self._open_positions = [p for p in self._open_positions if p.is_open]

                if not self._can_take_new_entries(now):
                    continue

                # Fetch 1m bars for all valid candidate strikes across CE (ATM, +50, +100) and PE (ATM, -50, -100)
                option_bars_by_token: Dict[int, Sequence[Bar1m]] = {}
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

                signal = self._strategy.evaluate(
                    spec, fut_bars, snapshot, option_bars_by_token
                )
                if signal is None:
                    if self._strategy.last_diagnostic:
                        self._log.info("[%s] No signal | %s", symbol, self._strategy.last_diagnostic)
                    continue

                signals_generated += 1
                self._storage.log_signal(signal)

                avail_margin = self._execution.get_available_margin()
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
                    continue

                pos, orders = self._execution.open_position(signal, decision.quantity, now=now)
                self._open_positions.append(pos)
                self._risk.record_entry(now)
                for ord_res in orders:
                    self._storage.log_order(ord_res, self._cfg.mode.value)
                self._storage.upsert_position(pos, self._cfg.mode.value)
                orders_opened += 1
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

            except Exception as exc:
                self._log.exception("Cycle error for %s: %s", symbol, exc)
                if exc.__class__.__name__ == "TokenException" or "invalid or has expired" in str(exc).lower():
                    self._auth_blocked_today = True
                    self._morning_login_prompted_date = None
                    self._maybe_send_morning_login_prompt(now)
                else:
                    self._notifier.send(f"ERROR {symbol}", str(exc))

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
                time_mod.sleep(self._cfg.poll_interval_seconds)
        except KeyboardInterrupt:
            self._log.info("Shutting down bot on keyboard interrupt.")
        return reports
