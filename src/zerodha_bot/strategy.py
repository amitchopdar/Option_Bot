"""Two-stage option buying strategy with DEMA(20), EMA(50), split volume, and partial exits."""

from __future__ import annotations

import math
import threading
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Deque, Dict, Optional, Sequence, Tuple

from .config import StrategyConfig, UnderlyingSpec
from .execution import brokerage_breakeven_price, brokerage_plus_profit_price, capped_pct_points
from .indicators import (
    chandelier_stop_long,
    check_15m_below_mas,
    dema_series,
    ema_series,
    rsi,
    session_vwap,
    top_most_ma_value,
    volume_sma,
)
from .kite_adapter import round_to_tick
from .models import (
    ArmedTrigger,
    Bar1m,
    ChainMetrics,
    OptionChainSnapshot,
    OptionQuote,
    OptionType,
    Position,
    SignalDirection,
    TradeSignal,
)
from .option_chain import OptionChainAnalyzer
from .volumetric_order_blocks import VolumetricOrderBlockEngine


class OptionBuyingStrategy:
    """
    Stage 1 (Directional Bias & ATM/ITM Strike Selection):
    - Futures EMA(9) vs EMA(21), Futures Price vs Session VWAP, RSI(14)
    - Option Chain PCR_OI, intraday ΔOI flow, and OI wall check
    - Evaluates candidate strikes in strict ATM-first priority:
      ATM and ATM-50 (1-step ITM) for CE; ATM and ATM+50 (1-step ITM) for PE on NIFTY.

    Stage 2 (Pre-Calculated Top-Most MA Trigger & Confirmation):
    1. Volume Filter: max(last_closed, forming) Option 1m vol >= 1.2x 20-bar avg
       AND Futures 1m vol >= 1.0x 20-bar avg
    2. Option Chart Confirmation: Price > Option VWAP (09:15 reset)
    3. 15-Minute Anti-Bounce Base: For the last 15 closed 1m candles, price never
       closed above the top-most MA and stayed below >= 3 of {EMA10, DEMA20, EMA50, EMA200}
       for >= 12/15 bars.
    4. Top-Most MA Crossover: Entry triggers as soon as price crosses above
       max(EMA10, DEMA20, EMA50, EMA200).
    """

    def __init__(
        self,
        config: StrategyConfig,
        analyzer: Optional[OptionChainAnalyzer] = None,
    ) -> None:
        self._cfg = config
        self._analyzer = analyzer or OptionChainAnalyzer()
        self.last_diagnostic: str = ""
        self.last_ob_decision: Optional[Dict[str, Any]] = None
        self._price_lock = threading.Lock()
        self._rolling_prices: Dict[int, Deque[Tuple[datetime, float]]] = {}

    @staticmethod
    def required_spike_pct_for_base(base_price: float, cfg: StrategyConfig) -> Optional[float]:
        """Return required 1m % upside move for a `20-80` base price, or None if outside band."""
        if base_price < cfg.spike_base_min_price or base_price > cfg.spike_base_max_price:
            return None
        if base_price <= cfg.spike_tier1_max_price:
            return cfg.spike_tier1_pct
        if base_price <= cfg.spike_tier2_max_price:
            return cfg.spike_tier2_pct
        return cfg.spike_tier3_pct

    def record_option_price(self, instrument_token: int, ts: datetime, price: float) -> None:
        """Append `(ts, price)` for rolling spike-window comparisons and prune stale points."""
        if instrument_token <= 0 or price <= 0:
            return
        cutoff = ts - timedelta(seconds=max(120, self._cfg.spike_window_seconds + 60))
        with self._price_lock:
            buf = self._rolling_prices.setdefault(instrument_token, deque())
            buf.append((ts, float(price)))
            while buf and buf[0][0] < cutoff:
                buf.popleft()

    def _get_rolling_1m_base_price(
        self,
        instrument_token: int,
        now: datetime,
        option_bars_1m: Sequence[Bar1m],
        using_live: bool,
    ) -> Tuple[Optional[float], str]:
        """
        Return the lowest sampled price in the trailing `spike_window_seconds` (75s) window
        from today's live rolling samples, falling back only to today's closed 1m bars.
        """
        window_start = now - timedelta(seconds=self._cfg.spike_window_seconds)
        with self._price_lock:
            buf = self._rolling_prices.get(instrument_token)
            if buf:
                window_prices = [
                    px for ts, px in buf if ts.date() == now.date() and window_start <= ts < now
                ]
                if window_prices:
                    return min(window_prices), "rolling_low_window"

        if using_live and len(option_bars_1m) >= 1 and option_bars_1m[-1].timestamp.date() == now.date():
            return float(option_bars_1m[-1].close), "prev_1m_bar"
        if not using_live and len(option_bars_1m) >= 2 and option_bars_1m[-2].timestamp.date() == now.date():
            return float(option_bars_1m[-2].close), "prev_1m_bar"
        return None, "no_1m_base"

    def _build_spike_signal(
        self,
        spec: UnderlyingSpec,
        spot_price: float,
        contract: OptionQuote,
        entry_price: float,
        ema10: float,
        base_px: float,
        move_pct: float,
        req_pct: float,
        base_src: str,
        eval_now: datetime,
    ) -> TradeSignal:
        direction = (
            SignalDirection.BULLISH_CE
            if contract.option_type == OptionType.CE
            else SignalDirection.BEARISH_PE
        )
        stop_loss = round_to_tick(max(0.5, ema10))
        tp_target = round_to_tick(entry_price * (1.0 + self._cfg.partial_tp_trigger_pct / 100.0))
        confidence = min(1.0, round(0.60 + max(0.0, move_pct - req_pct) / 100.0, 3))
        reason = (
            f"Spike={move_pct:.1f}%>={req_pct:.0f}% ({base_px:.2f}->{entry_price:.2f}); "
            f"SL=EMA10({stop_loss:.2f})"
        )
        self.last_diagnostic = f"SIGNAL={contract.tradingsymbol} | {reason}"
        return TradeSignal(
            underlying=spec.symbol,
            direction=direction,
            option_type=contract.option_type,
            contract=contract,
            entry_price=entry_price,
            stop_loss=stop_loss,
            target=tp_target,
            confidence=confidence,
            reason=reason,
            timestamp=eval_now,
            metadata={
                "spot": spot_price,
                "base_price_1m": round(base_px, 2),
                "base_source": base_src,
                "move_pct": round(move_pct, 2),
                "required_pct": req_pct,
                "opt_ema10": round(ema10, 2),
            },
        )

    def check_live_spike_tick(
        self,
        spec: UnderlyingSpec,
        contract: OptionQuote,
        ltp: float,
        ema10: float,
        now: datetime,
        ask: float = 0.0,
        spot_price: float = 0.0,
    ) -> Optional[TradeSignal]:
        """Evaluate a single live WebSocket tick against rolling-window spike tiers and 10 EMA."""
        if ltp <= 0 or ema10 <= 0:
            return None
        base_px, base_src = self._get_rolling_1m_base_price(
            contract.instrument_token, now, (), using_live=True
        )
        if base_px is None or base_px <= 0:
            return None
        req_pct = self.required_spike_pct_for_base(base_px, self._cfg)
        if req_pct is None:
            return None
        move_pct = ((ltp - base_px) / base_px) * 100.0
        if move_pct < req_pct:
            return None
        entry_price = round(ask if ask > 0 else ltp, 2)
        if self._cfg.require_entry_above_ema10 and entry_price <= ema10:
            return None
        return self._build_spike_signal(
            spec=spec,
            spot_price=spot_price,
            contract=contract,
            entry_price=entry_price,
            ema10=ema10,
            base_px=base_px,
            move_pct=move_pct,
            req_pct=req_pct,
            base_src=base_src,
            eval_now=now,
        )

    def evaluate_momentum_spike(
        self,
        spec: UnderlyingSpec,
        snapshot: OptionChainSnapshot,
        candidates: Sequence[OptionQuote],
        option_bars_by_token: Dict[int, Sequence[Bar1m]],
        now: Optional[datetime] = None,
        live_ltp_by_token: Optional[Dict[int, float]] = None,
    ) -> Optional[TradeSignal]:
        """
        Scan CE & PE options within spot strike range whose rolling 1m low base price was `20-80`,
        triggering Market entry if gain from the 1m rolling low hits tiered % (50/40/30%) and price > 10 EMA.
        """
        eval_now = now or snapshot.timestamp
        if not candidates:
            self.last_diagnostic = (
                f"MomentumSpike: No liquid CE/PE in spot range/price band (Spot={snapshot.spot_price:.1f})"
            )
            return None

        best_choice: Optional[
            Tuple[Tuple[float, float], OptionQuote, float, float, float, float, float, str]
        ] = None
        in_band_rejections: list[Tuple[float, str]] = []
        other_rejections: list[str] = []
        out_of_band_count = 0

        for contract in candidates:
            opt_bars = option_bars_by_token.get(contract.instrument_token, [])
            if len(opt_bars) < 10:
                other_rejections.append(f"{contract.tradingsymbol}:Warmup({len(opt_bars)}<10)")
                continue

            live_px = (live_ltp_by_token or {}).get(contract.instrument_token)
            using_live = live_px is not None and live_px > 0
            cur_price = (
                float(live_px)
                if using_live
                else (contract.ltp if contract.ltp > 0 else float(opt_bars[-1].close))
            )
            if cur_price <= 0:
                continue

            base_px, base_src = self._get_rolling_1m_base_price(
                contract.instrument_token, eval_now, opt_bars, using_live
            )
            if base_px is None or base_px <= 0:
                other_rejections.append(f"{contract.tradingsymbol}:Waiting1mBase")
                continue

            req_pct = self.required_spike_pct_for_base(base_px, self._cfg)
            if req_pct is None:
                out_of_band_count += 1
                continue

            move_pct = ((cur_price - base_px) / base_px) * 100.0
            if move_pct < req_pct:
                in_band_rejections.append(
                    (move_pct, f"{contract.tradingsymbol}:{move_pct:.1f}%<{req_pct:.0f}%@{base_px:.1f}")
                )
                continue

            ema10 = ema_series([b.close for b in opt_bars], 10)[-1]
            entry_price = round(contract.ask if contract.ask > 0 else cur_price, 2)
            if self._cfg.require_entry_above_ema10 and entry_price <= ema10:
                in_band_rejections.append(
                    (move_pct, f"{contract.tradingsymbol}:<=EMA10({entry_price:.1f}<={ema10:.1f})")
                )
                continue

            excess = move_pct - req_pct
            est_margin_per_lot = entry_price * (contract.lot_size or spec.lot_size)
            rank_key = (est_margin_per_lot, -excess)
            if best_choice is None or rank_key < best_choice[0]:
                best_choice = (
                    rank_key,
                    contract,
                    entry_price,
                    ema10,
                    base_px,
                    move_pct,
                    req_pct,
                    base_src,
                )

        if best_choice is None:
            in_band_rejections.sort(key=lambda item: item[0], reverse=True)
            parts = [msg for _, msg in in_band_rejections[:15]] + other_rejections[:4]
            if out_of_band_count:
                parts.append(f"+{out_of_band_count} outside 20-80")
            self.last_diagnostic = f"MomentumSpike | {', '.join(parts)}"
            return None

        _, contract, entry_price, ema10, base_px, move_pct, req_pct, base_src = best_choice
        return self._build_spike_signal(
            spec=spec,
            spot_price=snapshot.spot_price,
            contract=contract,
            entry_price=entry_price,
            ema10=ema10,
            base_px=base_px,
            move_pct=move_pct,
            req_pct=req_pct,
            base_src=base_src,
            eval_now=eval_now,
        )

    def evaluate(
        self,
        spec: UnderlyingSpec,
        futures_bars_1m: Sequence[Bar1m],
        snapshot: OptionChainSnapshot,
        option_bars_by_token: Dict[int, Sequence[Bar1m]],
        ob_context: Optional[Dict[str, Any]] = None,
        ob_engine: Optional[VolumetricOrderBlockEngine] = None,
        forming_fut_vol: int = 0,
        forming_opt_vol_by_token: Optional[Dict[int, int]] = None,
        live_ltp_by_token: Optional[Dict[int, float]] = None,
    ) -> Optional[TradeSignal]:
        self.last_ob_decision = None
        min_fut_bars = max(
            self._cfg.ema_slow, self._cfg.rsi_period + 1, self._cfg.volume_avg_period + 1
        )
        if len(futures_bars_1m) < min_fut_bars:
            self.last_diagnostic = f"Stage1: FutBars={len(futures_bars_1m)}<{min_fut_bars}"
            return None

        fut_closes = [b.close for b in futures_bars_1m]
        fast_ema = ema_series(fut_closes, self._cfg.ema_fast)[-1]
        slow_ema = ema_series(fut_closes, self._cfg.ema_slow)[-1]
        cur_rsi = rsi(fut_closes, self._cfg.rsi_period)
        fut_vwap = session_vwap(futures_bars_1m)
        if cur_rsi is None or fut_vwap is None:
            self.last_diagnostic = "Stage1: MissingRSIorVWAP"
            return None

        fut_price = snapshot.futures_price if snapshot.futures_price > 0 else fut_closes[-1]
        metrics = self._analyzer.compute_metrics(snapshot)

        bull_score, bull_reasons = self._score_bullish(
            fut_price, fast_ema, slow_ema, cur_rsi, fut_vwap, metrics
        )
        bear_score, bear_reasons = self._score_bearish(
            fut_price, fast_ema, slow_ema, cur_rsi, fut_vwap, metrics
        )

        side_plans = self._select_side_plans(bull_score, bull_reasons, bear_score, bear_reasons)
        if not side_plans:
            bull_txt = ",".join(bull_reasons) or "none"
            bear_txt = ",".join(bear_reasons) or "none"
            self.last_diagnostic = (
                f"Stage1: Bull={bull_score:.2f}[{bull_txt}] "
                f"Bear={bear_score:.2f}[{bear_txt}] < {self._cfg.min_confidence:.2f}"
            )
            return None

        rejections: list[str] = []
        for direction, opt_type, side_conf, stage1_reasons in side_plans:
            ob_reason_tag = ""
            ob_decision_for_side: Optional[Dict[str, Any]] = None
            confidence = side_conf
            if ob_engine is not None and ob_context is not None:
                ob_allowed, adj_conf, ob_reason_tag, ob_decision_for_side = (
                    ob_engine.evaluate_entry_gate(direction, ob_context, confidence)
                )
                self.last_ob_decision = ob_decision_for_side
                if not ob_allowed:
                    rejections.append(f"{direction.value}:OB({ob_reason_tag})")
                    continue
                confidence = adj_conf

            candidates = self._analyzer.select_candidate_contracts(
                snapshot, spec, opt_type, self._cfg
            )
            if not candidates:
                rejections.append(f"NoLiquid{opt_type.value}")
                continue

            best: Optional[Tuple[OptionQuote, list[str], Dict[str, object]]] = None
            for contract in candidates:
                opt_bars = option_bars_by_token.get(contract.instrument_token, [])
                f_opt_vol = (forming_opt_vol_by_token or {}).get(contract.instrument_token, 0)
                live_px = (live_ltp_by_token or {}).get(contract.instrument_token)
                ok, stage2_reasons, meta = self._confirm_option_1m_chart(
                    futures_bars_1m,
                    opt_bars,
                    forming_fut_vol=forming_fut_vol,
                    forming_opt_vol=f_opt_vol,
                    live_ltp=live_px,
                )
                if not ok:
                    rejections.append(f"{contract.tradingsymbol}:{meta.get('reason', 'Blocked')}")
                    continue
                best = (contract, stage2_reasons, meta)
                break

            if best is None:
                continue

            contract, stage2_reasons, meta = best
            entry = contract.ask if contract.ask > 0 else contract.ltp
            sl_dist = capped_pct_points(entry, self._cfg.stop_loss_pct, self._cfg.max_stop_loss_pts)
            trig_dist = capped_pct_points(
                entry, self._cfg.trailing_trigger_pct, self._cfg.trailing_max_trigger_pts
            )
            stop_loss = round_to_tick(max(0.5, entry - sl_dist))
            trail_trigger = round_to_tick(entry + trig_dist)

            all_reasons = list(stage1_reasons) + stage2_reasons
            if ob_reason_tag:
                all_reasons.append(ob_reason_tag)
            self.last_diagnostic = (
                f"SIGNAL={contract.tradingsymbol} Stage1={confidence:.2f} | {'; '.join(all_reasons)}"
            )
            meta.update(
                {
                    "spot": snapshot.spot_price,
                    "futures": fut_price,
                    "fut_ema_fast": round(fast_ema, 2),
                    "fut_ema_slow": round(slow_ema, 2),
                    "fut_rsi": cur_rsi,
                    "fut_vwap": fut_vwap,
                    "pcr_oi": metrics.pcr_oi,
                    "max_pain": metrics.max_pain_strike,
                }
            )
            if ob_decision_for_side is not None:
                meta["ob_decision"] = ob_decision_for_side
                self.last_ob_decision = ob_decision_for_side
            if ob_context is not None:
                meta["ob_context"] = {
                    "dist_to_supply_pts": ob_context.get("dist_to_supply_pts"),
                    "dist_to_demand_pts": ob_context.get("dist_to_demand_pts"),
                    "inside_supply_zone": ob_context.get("inside_supply_zone"),
                    "inside_demand_zone": ob_context.get("inside_demand_zone"),
                    "supply_vol_ratio": ob_context.get("supply_vol_ratio"),
                    "demand_vol_ratio": ob_context.get("demand_vol_ratio"),
                    "futures_symbol": ob_context.get("futures_symbol"),
                    "latest_basis": ob_context.get("latest_basis"),
                    "data_stale": ob_context.get("data_stale"),
                }

            return TradeSignal(
                underlying=spec.symbol,
                direction=direction,
                option_type=opt_type,
                contract=contract,
                entry_price=round(entry, 2),
                stop_loss=stop_loss,
                target=trail_trigger,
                confidence=round(confidence, 3),
                reason="; ".join(all_reasons),
                timestamp=datetime.now(),
                metadata=meta,
            )

        prefix = (
            f"DualStage2(Bull={bull_score:.2f},Bear={bear_score:.2f})"
            if self._cfg.stage1_bias_mode.upper() == "DUAL"
            else f"Stage1={side_plans[0][0].value}({side_plans[0][2]:.2f})"
        )
        self.last_diagnostic = f"{prefix} | Stage2: {', '.join(rejections)}"
        return None

    def _select_side_plans(
        self,
        bull_score: float,
        bull_reasons: list[str],
        bear_score: float,
        bear_reasons: list[str],
    ) -> list[Tuple[SignalDirection, OptionType, float, list[str]]]:
        """Return ordered `(direction, option_type, confidence, reasons)` list to evaluate."""
        if self._cfg.stage1_bias_mode.upper() == "DUAL":
            ce = (SignalDirection.BULLISH_CE, OptionType.CE, bull_score, bull_reasons)
            pe = (SignalDirection.BEARISH_PE, OptionType.PE, bear_score, bear_reasons)
            return [ce, pe] if bull_score >= bear_score else [pe, ce]

        if bull_score >= bear_score and bull_score >= self._cfg.min_confidence:
            return [(SignalDirection.BULLISH_CE, OptionType.CE, bull_score, bull_reasons)]
        if bear_score > bull_score and bear_score >= self._cfg.min_confidence:
            return [(SignalDirection.BEARISH_PE, OptionType.PE, bear_score, bear_reasons)]
        return []

    def _confirm_option_1m_chart(
        self,
        futures_bars_1m: Sequence[Bar1m],
        option_bars_1m: Sequence[Bar1m],
        forming_fut_vol: int = 0,
        forming_opt_vol: int = 0,
        live_ltp: Optional[float] = None,
    ) -> Tuple[bool, list[str], Dict[str, object]]:
        """Validate split volume filter, > VWAP, 15m below >=3 MAs, and top-most MA cross."""
        min_opt_bars = max(200, self._cfg.ma_below_lookback_bars + 1)
        if len(option_bars_1m) < min_opt_bars:
            return False, [], {"reason": f"Warmup({len(option_bars_1m)}<{min_opt_bars})"}
        if len(futures_bars_1m) < self._cfg.volume_avg_period + 1:
            return False, [], {"reason": f"FutBars({len(futures_bars_1m)})"}

        # 1. Volume Filter: max(last_closed, forming) Option & Futures >= surge multipliers
        fut_avg_vol = volume_sma(futures_bars_1m, self._cfg.volume_avg_period)
        opt_avg_vol = volume_sma(option_bars_1m, self._cfg.volume_avg_period)
        if not fut_avg_vol or fut_avg_vol <= 0 or not opt_avg_vol or opt_avg_vol <= 0:
            return False, [], {"reason": "ZeroVolAvg"}

        eff_fut_vol = max(futures_bars_1m[-1].volume, forming_fut_vol)
        eff_opt_vol = max(option_bars_1m[-1].volume, forming_opt_vol)
        fut_vol_ratio = round(eff_fut_vol / fut_avg_vol, 2)
        opt_vol_ratio = round(eff_opt_vol / opt_avg_vol, 2)

        if opt_vol_ratio < self._cfg.option_volume_surge_multiplier:
            return False, [], {"reason": f"OptVol({opt_vol_ratio:.2f}x<{self._cfg.option_volume_surge_multiplier:.1f}x)"}
        if fut_vol_ratio < self._cfg.futures_volume_surge_multiplier:
            return False, [], {"reason": f"FutVol({fut_vol_ratio:.2f}x<{self._cfg.futures_volume_surge_multiplier:.1f}x)"}

        # 2. Option Chart Confirmation: Price > Option VWAP
        opt_closes = [b.close for b in option_bars_1m]
        opt_lows = [b.low for b in option_bars_1m]
        using_live = live_ltp is not None and live_ltp > 0
        eval_price = float(live_ltp) if using_live else opt_closes[-1]
        opt_vwap = session_vwap(option_bars_1m)
        if opt_vwap is None or eval_price <= opt_vwap:
            return False, [], {"reason": f"<=VWAP({eval_price:.1f}<={opt_vwap})"}

        opt_ema10 = ema_series(opt_closes, 10)
        opt_dema20 = dema_series(opt_closes, 20)
        opt_ema50 = ema_series(opt_closes, 50)
        opt_ema200 = ema_series(opt_closes, 200)

        # 3. 15-Minute Anti-Bounce Base OR Shallow Pullback-Reversal (Option A)
        end_excl = len(opt_closes) if using_live else (len(opt_closes) - 1)
        base_ok, base_reason = check_15m_below_mas(
            opt_closes,
            opt_ema10,
            opt_dema20,
            opt_ema50,
            opt_ema200,
            end_exclusive=end_excl,
            lookback_bars=self._cfg.ma_below_lookback_bars,
            min_below_bars=self._cfg.ma_below_min_bars,
            min_mas_below=self._cfg.ma_below_min_count,
            lows=opt_lows,
        )
        if not base_ok:
            return False, [], {"reason": base_reason}

        # 4. Top-Most MA Cross: Price must cross above max(EMA10, DEMA20, EMA50, EMA200)
        top_ma, top_ma_label = top_most_ma_value(
            opt_ema10[-1], opt_dema20[-1], opt_ema50[-1], opt_ema200[-1]
        )
        if eval_price <= top_ma:
            return False, [], {"reason": f"<=TopMA({top_ma_label}:{eval_price:.1f}<={top_ma:.1f})"}

        reasons = [
            f"OptVol={opt_vol_ratio:.2f}x",
            f"FutVol={fut_vol_ratio:.2f}x",
            "Opt>VWAP",
            base_reason,
            f"CrossTopMA={top_ma_label}({top_ma:.2f})",
        ]
        meta: Dict[str, object] = {
            "fut_vol_ratio": fut_vol_ratio,
            "opt_vol_ratio": opt_vol_ratio,
            "opt_close": round(eval_price, 2),
            "opt_vwap": opt_vwap,
            "opt_ema10": round(opt_ema10[-1], 2),
            "opt_dema20": round(opt_dema20[-1], 2),
            "opt_ema50": round(opt_ema50[-1], 2),
            "opt_ema200": round(opt_ema200[-1], 2),
            "top_ma_label": top_ma_label,
            "top_ma_value": round(top_ma, 2),
            "crossover_fired": f"Price>{top_ma_label}",
        }
        return True, reasons, meta

    def prepare_armed_triggers(
        self,
        spec: UnderlyingSpec,
        futures_bars_1m: Sequence[Bar1m],
        snapshot: OptionChainSnapshot,
        option_bars_by_token: Dict[int, Sequence[Bar1m]],
        ob_context: Optional[Dict[str, Any]] = None,
        ob_engine: Optional[VolumetricOrderBlockEngine] = None,
        now: Optional[datetime] = None,
    ) -> list[ArmedTrigger]:
        """
        Pre-calculate ATM & 1-step ITM top-most MA entry trigger prices from Stage 1 + 15m base.
        Returns triggers ordered by priority (0=ATM, 1=1-step ITM).
        """
        self.last_ob_decision = None
        min_fut_bars = max(
            self._cfg.ema_slow, self._cfg.rsi_period + 1, self._cfg.volume_avg_period + 1
        )
        if len(futures_bars_1m) < min_fut_bars:
            return []

        fut_closes = [b.close for b in futures_bars_1m]
        fast_ema = ema_series(fut_closes, self._cfg.ema_fast)[-1]
        slow_ema = ema_series(fut_closes, self._cfg.ema_slow)[-1]
        cur_rsi = rsi(fut_closes, self._cfg.rsi_period)
        fut_vwap = session_vwap(futures_bars_1m)
        fut_avg_vol = volume_sma(futures_bars_1m, self._cfg.volume_avg_period)
        if cur_rsi is None or fut_vwap is None or not fut_avg_vol or fut_avg_vol <= 0:
            return []

        fut_price = snapshot.futures_price if snapshot.futures_price > 0 else fut_closes[-1]
        metrics = self._analyzer.compute_metrics(snapshot)

        bull_score, bull_reasons = self._score_bullish(
            fut_price, fast_ema, slow_ema, cur_rsi, fut_vwap, metrics
        )
        bear_score, bear_reasons = self._score_bearish(
            fut_price, fast_ema, slow_ema, cur_rsi, fut_vwap, metrics
        )

        side_plans = self._select_side_plans(bull_score, bull_reasons, bear_score, bear_reasons)
        if not side_plans:
            return []

        fut_token = snapshot.futures.instrument_token if snapshot.futures is not None else 0
        last_fut_vol = futures_bars_1m[-1].volume
        armed: list[ArmedTrigger] = []
        min_opt_bars = max(200, self._cfg.ma_below_lookback_bars)

        for direction, opt_type, side_conf, stage1_reasons in side_plans:
            ob_reason_tag = ""
            ob_decision_for_side: Optional[Dict[str, Any]] = None
            confidence = side_conf
            if ob_engine is not None and ob_context is not None:
                ob_allowed, adj_conf, ob_reason_tag, ob_decision_for_side = (
                    ob_engine.evaluate_entry_gate(direction, ob_context, confidence)
                )
                self.last_ob_decision = ob_decision_for_side
                if not ob_allowed:
                    continue
                confidence = adj_conf

            candidates = self._analyzer.select_candidate_contracts(
                snapshot, spec, opt_type, self._cfg
            )
            if not candidates:
                continue

            base_reasons = list(stage1_reasons)
            if ob_reason_tag:
                base_reasons.append(ob_reason_tag)

            for priority, contract in enumerate(candidates):
                opt_bars = option_bars_by_token.get(contract.instrument_token, [])
                if len(opt_bars) < min_opt_bars:
                    continue
                opt_avg_vol = volume_sma(opt_bars, self._cfg.volume_avg_period)
                opt_vwap = session_vwap(opt_bars)
                if not opt_avg_vol or opt_avg_vol <= 0 or opt_vwap is None:
                    continue

                opt_closes = [b.close for b in opt_bars]
                opt_lows = [b.low for b in opt_bars]
                opt_ema10 = ema_series(opt_closes, 10)
                opt_dema20 = dema_series(opt_closes, 20)
                opt_ema50 = ema_series(opt_closes, 50)
                opt_ema200 = ema_series(opt_closes, 200)

                base_ok, base_reason = check_15m_below_mas(
                    opt_closes,
                    opt_ema10,
                    opt_dema20,
                    opt_ema50,
                    opt_ema200,
                    end_exclusive=len(opt_closes),
                    lookback_bars=self._cfg.ma_below_lookback_bars,
                    min_below_bars=self._cfg.ma_below_min_bars,
                    min_mas_below=self._cfg.ma_below_min_count,
                    lows=opt_lows,
                )
                if not base_ok:
                    continue

                top_ma, top_ma_label = top_most_ma_value(
                    opt_ema10[-1], opt_dema20[-1], opt_ema50[-1], opt_ema200[-1]
                )
                meta: Dict[str, Any] = {
                    "spot": snapshot.spot_price,
                    "futures": fut_price,
                    "fut_ema_fast": round(fast_ema, 2),
                    "fut_ema_slow": round(slow_ema, 2),
                    "fut_rsi": cur_rsi,
                    "fut_vwap": fut_vwap,
                    "pcr_oi": metrics.pcr_oi,
                    "max_pain": metrics.max_pain_strike,
                    "opt_vwap": opt_vwap,
                    "opt_ema10": round(opt_ema10[-1], 2),
                    "opt_dema20": round(opt_dema20[-1], 2),
                    "opt_ema50": round(opt_ema50[-1], 2),
                    "opt_ema200": round(opt_ema200[-1], 2),
                    "top_ma_label": top_ma_label,
                    "top_ma_value": round(top_ma, 2),
                    "base_15m": base_reason,
                    "prefer_marketable_limit": True,
                    "trigger_source": "WS_ARMED_TRIGGER",
                }
                if ob_decision_for_side is not None:
                    meta["ob_decision"] = ob_decision_for_side

                armed.append(
                    ArmedTrigger(
                        underlying=spec.symbol,
                        direction=direction,
                        option_type=opt_type,
                        contract=contract,
                        priority=priority,
                        trigger_price=round(top_ma, 2),
                        top_ma_label=top_ma_label,
                        opt_vwap=opt_vwap,
                        opt_vol_avg=opt_avg_vol,
                        last_closed_opt_vol=opt_bars[-1].volume,
                        fut_token=fut_token,
                        fut_vol_avg=fut_avg_vol,
                        last_closed_fut_vol=last_fut_vol,
                        confidence=round(confidence, 3),
                        reasons=tuple(base_reasons + [base_reason, f"CrossTopMA={top_ma_label}({top_ma:.2f})"]),
                        metadata=meta,
                        armed_at=now or datetime.now(),
                    )
                )
        return armed

    def build_signal_from_armed_trigger(
        self,
        trigger: ArmedTrigger,
        entry_price: float,
        eff_opt_vol: int,
        eff_fut_vol: int,
        now: Optional[datetime] = None,
    ) -> TradeSignal:
        """Convert a fired ArmedTrigger into an actionable TradeSignal."""
        sl_dist = capped_pct_points(
            entry_price, self._cfg.stop_loss_pct, self._cfg.max_stop_loss_pts
        )
        trig_dist = capped_pct_points(
            entry_price, self._cfg.trailing_trigger_pct, self._cfg.trailing_max_trigger_pts
        )
        stop_loss = round_to_tick(max(0.5, entry_price - sl_dist))
        trail_trigger = round_to_tick(entry_price + trig_dist)
        opt_vol_ratio = round(eff_opt_vol / max(trigger.opt_vol_avg, 1.0), 2)
        fut_vol_ratio = round(eff_fut_vol / max(trigger.fut_vol_avg, 1.0), 2)

        reasons = list(trigger.reasons) + [
            f"OptVol={opt_vol_ratio:.2f}x",
            f"FutVol={fut_vol_ratio:.2f}x",
            "Opt>VWAP",
        ]
        meta = dict(trigger.metadata)
        meta.update(
            {
                "opt_close": round(entry_price, 2),
                "opt_vol_ratio": opt_vol_ratio,
                "fut_vol_ratio": fut_vol_ratio,
                "crossover_fired": f"Price>{trigger.top_ma_label}",
            }
        )
        return TradeSignal(
            underlying=trigger.underlying,
            direction=trigger.direction,
            option_type=trigger.option_type,
            contract=trigger.contract,
            entry_price=round(entry_price, 2),
            stop_loss=stop_loss,
            target=trail_trigger,
            confidence=trigger.confidence,
            reason="; ".join(reasons),
            timestamp=now or datetime.now(),
            metadata=meta,
        )

    def _score_bullish(
        self,
        price: float,
        fast_ema: float,
        slow_ema: float,
        cur_rsi: float,
        cur_vwap: float,
        metrics: ChainMetrics,
    ) -> Tuple[float, list[str]]:
        score = 0.0
        reasons: list[str] = []

        if fast_ema > slow_ema:
            score += 0.25
            reasons.append(f"EMA{self._cfg.ema_fast}>{self._cfg.ema_slow}")
        if price > cur_vwap:
            score += 0.20
            reasons.append("Fut>VWAP")
        if self._cfg.rsi_bull_min <= cur_rsi <= self._cfg.rsi_bull_max:
            score += 0.20
            reasons.append(f"RSI={cur_rsi:.1f}")
        if metrics.pcr_oi >= self._cfg.pcr_bull_min:
            score += 0.20
            reasons.append(f"PCR={metrics.pcr_oi:.2f}")
        if metrics.total_pe_oi_change > metrics.total_ce_oi_change:
            score += 0.15
            reasons.append("PutOI>CallOI")

        if metrics.resistance_strike <= metrics.spot_price:
            score -= 0.15
            reasons.append("Wall(-0.15)")

        return max(0.0, score), reasons

    def _score_bearish(
        self,
        price: float,
        fast_ema: float,
        slow_ema: float,
        cur_rsi: float,
        cur_vwap: float,
        metrics: ChainMetrics,
    ) -> Tuple[float, list[str]]:
        score = 0.0
        reasons: list[str] = []

        if fast_ema < slow_ema:
            score += 0.25
            reasons.append(f"EMA{self._cfg.ema_fast}<{self._cfg.ema_slow}")
        if price < cur_vwap:
            score += 0.20
            reasons.append("Fut<VWAP")
        if self._cfg.rsi_bear_min <= cur_rsi <= self._cfg.rsi_bear_max:
            score += 0.20
            reasons.append(f"RSI={cur_rsi:.1f}")
        if metrics.pcr_oi <= self._cfg.pcr_bear_max:
            score += 0.20
            reasons.append(f"PCR={metrics.pcr_oi:.2f}")
        if metrics.total_ce_oi_change > metrics.total_pe_oi_change:
            score += 0.15
            reasons.append("CallOI>PutOI")

        if metrics.support_strike >= metrics.spot_price:
            score -= 0.15
            reasons.append("Wall(-0.15)")

        return max(0.0, score), reasons

    def check_exit(
        self,
        position: Position,
        current_ltp: float,
        option_bars_1m: Sequence[Bar1m],
    ) -> Optional[str]:
        """Dispatch exit check according to configured `exit_mode`."""
        if self._cfg.exit_mode.upper() == "INR_PROFIT_STAIRCASE":
            return self._check_exit_inr_staircase(position, current_ltp, option_bars_1m)
        return self._check_exit_chandelier(position, current_ltp, option_bars_1m)

    def _check_exit_inr_staircase(
        self,
        position: Position,
        current_ltp: float,
        option_bars_1m: Sequence[Bar1m],
    ) -> Optional[str]:
        """
        INR Profit-Staircase SL & 20 EMA Switch:
        - Initial SL: Option 1m EMA(10) (set at entry)
        - >= 2500 INR profit: SL moves to cost + brokerage breakeven
        - > 3500 INR profit: SL locks +500 INR + brokerage, and +500 per +1000 INR profit
        - > 5000 INR profit (or post-TP1 runner): SL = max(already locked SL, step SL, 1m EMA(20))
        """
        position.current_price = current_ltp
        if current_ltp > position.highest_price:
            position.highest_price = current_ltp

        qty = max(1, position.quantity)
        peak_gross_inr = (position.highest_price - position.entry_price) * qty
        be_sl = brokerage_plus_profit_price(position.entry_price, qty, 0.0)

        if peak_gross_inr >= self._cfg.profit_breakeven_inr:
            position.trailing_active = True
            if be_sl > position.stop_loss:
                position.stop_loss = be_sl

        if peak_gross_inr > self._cfg.profit_trail_start_inr:
            step_inr = max(1.0, self._cfg.profit_trail_step_inr)
            steps = 1 + int((peak_gross_inr - self._cfg.profit_trail_start_inr) // step_inr)
            locked_inr = max(1, steps) * self._cfg.profit_trail_lock_inr
            step_sl = brokerage_plus_profit_price(position.entry_price, qty, locked_inr)
            if step_sl > position.stop_loss:
                position.stop_loss = step_sl

        if (
            peak_gross_inr > self._cfg.profit_ema20_switch_inr or position.partial_profit_booked
        ) and len(option_bars_1m) >= 20:
            ema20 = ema_series([b.close for b in option_bars_1m], 20)[-1]
            ema20_sl = round_to_tick(max(0.5, ema20))
            if ema20_sl > position.stop_loss:
                position.stop_loss = ema20_sl

        if current_ltp <= position.stop_loss:
            if position.stop_loss > be_sl:
                return "TRAILING_SL"
            if position.trailing_active or (
                position.entry_price > 0 and position.stop_loss >= position.entry_price
            ):
                return "BREAKEVEN_SL"
            return "STOP_LOSS"

        return None

    def _check_exit_chandelier(
        self,
        position: Position,
        current_ltp: float,
        option_bars_1m: Sequence[Bar1m],
    ) -> Optional[str]:
        """
        Three-phase exit & trailing management:
        1. Phase 1 (0% to < Breakeven trigger): HWM trails by min(stop_loss_pct%, max_stop_loss_pts).
        2. Phase 2 (>= min(4%, 8 pts)): Locks brokerage-recovered breakeven floor as a cushion.
        3. Phase 3 (>= min(12%, 15 pts)): Engages Chandelier Trail (k=2.0 -> k=1.2 at min(30%, 40 pts)).
        """
        position.current_price = current_ltp
        if current_ltp > position.highest_price:
            position.highest_price = current_ltp

        if position.entry_price > 0:
            gain_pts = position.highest_price - position.entry_price
            cur_gain_pct = ((current_ltp - position.entry_price) / position.entry_price) * 100.0
        else:
            gain_pts = 0.0
            cur_gain_pct = 0.0

        if self._cfg.hard_tp_pct > 0 and cur_gain_pct >= self._cfg.hard_tp_pct:
            return "TAKE_PROFIT"

        # Phase 1: High-Water-Mark trailing from entry using min(stop_loss_pct, max_stop_loss_pts)
        sl_dist = capped_pct_points(
            position.highest_price, self._cfg.stop_loss_pct, self._cfg.max_stop_loss_pts
        )
        hwm_sl = round_to_tick(max(0.5, position.highest_price - sl_dist))
        if hwm_sl > position.stop_loss:
            position.stop_loss = hwm_sl

        # Phase 2: Brokerage-safe Breakeven floor at min(breakeven_trigger_pct, breakeven_max_trigger_pts)
        be_trigger_pts = capped_pct_points(
            position.entry_price,
            self._cfg.breakeven_trigger_pct,
            self._cfg.breakeven_max_trigger_pts,
        )
        be_sl = brokerage_breakeven_price(
            position.entry_price,
            position.quantity,
            slippage_buffer_pts=self._cfg.breakeven_slippage_buffer_pts,
        )
        if position.entry_price > 0 and gain_pts >= be_trigger_pts and be_sl > position.stop_loss:
            position.stop_loss = be_sl

        # Phase 3: Chandelier Trail at min(trailing_trigger_pct, trailing_max_trigger_pts)
        trail_trigger_pts = capped_pct_points(
            position.entry_price,
            self._cfg.trailing_trigger_pct,
            self._cfg.trailing_max_trigger_pts,
        )
        if position.entry_price > 0 and gain_pts >= trail_trigger_pts:
            position.trailing_active = True
            tighten_pts = capped_pct_points(
                position.entry_price,
                self._cfg.chandelier_tighten_pct,
                self._cfg.chandelier_tighten_max_pts,
            )
            k = (
                self._cfg.chandelier_mult_tight
                if gain_pts >= tighten_pts
                else self._cfg.chandelier_mult_base
            )
            chand_raw = chandelier_stop_long(
                option_bars_1m,
                lookback=self._cfg.chandelier_lookback,
                atr_period=self._cfg.chandelier_atr_period,
                atr_mult=k,
                highest_price_override=position.highest_price,
                since_ts=position.opened_at,
            )
            if chand_raw is not None:
                trailed_sl = round_to_tick(max(be_sl, chand_raw))
            else:
                pct_trail = position.highest_price * (1.0 - self._cfg.trailing_sl_offset_pct / 100.0)
                trailed_sl = round_to_tick(max(be_sl, pct_trail))

            if trailed_sl > position.stop_loss:
                position.stop_loss = trailed_sl

        if current_ltp <= position.stop_loss:
            if position.trailing_active:
                return "TRAILING_SL"
            if position.entry_price > 0 and position.stop_loss >= position.entry_price:
                return "BREAKEVEN_SL"
            return "STOP_LOSS"

        ema_mode = self._cfg.exit_ema10_mode.upper()
        run_ema10 = (ema_mode == "ALWAYS") or (
            ema_mode == "PRE_TRAILING" and not position.trailing_active
        )
        if run_ema10 and len(option_bars_1m) >= 10:
            opt_closes = [b.close for b in option_bars_1m]
            opt_ema10 = ema_series(opt_closes, 10)[-1]
            if opt_closes[-1] < opt_ema10:
                return "OPT_1M_BELOW_EMA10"

        return None

    @staticmethod
    def _calc_partial_sell_qty(
        position: Position,
        current_ltp: float,
        trigger_pct: float,
        book_pct: float,
    ) -> Optional[int]:
        """Compute rounded-up lot sell quantity for a partial TP stage, leaving >= 1 lot."""
        if (
            trigger_pct <= 0
            or position.entry_price <= 0
            or position.lot_size <= 0
            or position.quantity < position.lot_size * 2
        ):
            return None
        cur_gain_pct = ((current_ltp - position.entry_price) / position.entry_price) * 100.0
        if cur_gain_pct < trigger_pct:
            return None
        total_lots = position.quantity // position.lot_size
        if total_lots < 2:
            return None
        target_lots = math.ceil(total_lots * (book_pct / 100.0)) if book_pct > 0 else (total_lots // 2)
        book_lots = min(total_lots - 1, max(1, target_lots))
        sell_qty = book_lots * position.lot_size
        return sell_qty if sell_qty > 0 else None

    def check_partial_tp(self, position: Position, current_ltp: float) -> Optional[int]:
        """Return partial sell qty for TP1 (e.g., ceil(lots * 50%) at +100%)."""
        if position.partial_profit_booked:
            return None
        return self._calc_partial_sell_qty(
            position,
            current_ltp,
            self._cfg.partial_tp_trigger_pct,
            self._cfg.partial_tp_book_pct,
        )

    def check_partial_tp2(self, position: Position, current_ltp: float) -> Optional[int]:
        """Return partial sell qty for TP2 (e.g., ceil(remaining_lots * 50%) at +120%)."""
        if not position.partial_profit_booked or position.tp2_profit_booked:
            return None
        return self._calc_partial_sell_qty(
            position,
            current_ltp,
            self._cfg.partial_tp2_trigger_pct,
            self._cfg.partial_tp2_book_pct,
        )

    def evaluate_ob_position_management(
        self,
        position: Position,
        ob_engine: VolumetricOrderBlockEngine,
        ob_context: Dict[str, Any],
        is_overnight_check: bool = False,
    ) -> Dict[str, Any]:
        """
        Evaluate non-blocking Volumetric OB partial-booking, trailing-SL tightening,
        and overnight-hold warnings after baseline stop-loss/exit checks have run.
        """
        advice = ob_engine.evaluate_exit_advice(
            position, ob_context, is_overnight_check=is_overnight_check
        )
        if advice.get("tighten_trailing_sl") and position.highest_price > position.entry_price:
            tighter_offset = max(2.0, self._cfg.trailing_sl_offset_pct * 0.5)
            tightened_sl = round_to_tick(
                position.highest_price * (1.0 - tighter_offset / 100.0)
            )
            if tightened_sl > position.stop_loss:
                position.trailing_active = True
                position.stop_loss = tightened_sl
                advice["new_stop_loss"] = tightened_sl
        return advice
