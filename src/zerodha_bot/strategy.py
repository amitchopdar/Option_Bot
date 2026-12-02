"""Two-stage option buying strategy with DEMA(20), EMA(50), split volume, and partial exits."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Dict, Optional, Sequence, Tuple

from .config import StrategyConfig, UnderlyingSpec
from .indicators import (
    dema_series,
    detect_any_golden_cross,
    ema_series,
    rsi,
    session_vwap,
    volume_sma,
)
from .kite_adapter import round_to_tick
from .models import (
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


class OptionBuyingStrategy:
    """
    Stage 1 (Directional Bias & Multi-Strike Selection):
    - Futures EMA(9) vs EMA(21), Futures Price vs Session VWAP, RSI(14)
    - Option Chain PCR_OI, intraday ΔOI flow, and OI wall check
    - Evaluates candidate strikes: ATM, ATM+1*step, ATM+2*step for CE
      and ATM, ATM-1*step, ATM-2*step for PE (ATM, ±50, ±100 on NIFTY)

    Stage 2 (1-Minute Option Contract Confirmation — ALL Required):
    1. Volume Filter: Option 1m vol >= 1.5x 20-bar avg AND Futures 1m vol >= 1.0x 20-bar avg
    2. Option Chart Confirmation: Close > Option VWAP (09:15 reset),
       Close > EMA(9), Close > DEMA(20), and Close > EMA(50)
    3. 1-Minute Golden Crossover: Any 1 of EMA(10)xDEMA(20), DEMA(20)xEMA(50),
       or EMA(50)xEMA(200) within lookback window while Close > DEMA(20) & Close > EMA(50)

    Exits (Full Position):
    - Initial Stop-Loss (-20%)
    - Once profit hits +15%, activate 10% Trailing SL from highest price reached
    - Or exit immediately if a closed 1m option candle closes below EMA(10)
    """

    def __init__(
        self,
        config: StrategyConfig,
        analyzer: Optional[OptionChainAnalyzer] = None,
    ) -> None:
        self._cfg = config
        self._analyzer = analyzer or OptionChainAnalyzer()
        self.last_diagnostic: str = ""

    def evaluate(
        self,
        spec: UnderlyingSpec,
        futures_bars_1m: Sequence[Bar1m],
        snapshot: OptionChainSnapshot,
        option_bars_by_token: Dict[int, Sequence[Bar1m]],
    ) -> Optional[TradeSignal]:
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

        if bull_score >= bear_score and bull_score >= self._cfg.min_confidence:
            direction = SignalDirection.BULLISH_CE
            opt_type = OptionType.CE
            confidence = bull_score
            stage1_reasons = bull_reasons
        elif bear_score > bull_score and bear_score >= self._cfg.min_confidence:
            direction = SignalDirection.BEARISH_PE
            opt_type = OptionType.PE
            confidence = bear_score
            stage1_reasons = bear_reasons
        else:
            bull_txt = ",".join(bull_reasons) or "none"
            bear_txt = ",".join(bear_reasons) or "none"
            self.last_diagnostic = (
                f"Stage1: Bull={bull_score:.2f}[{bull_txt}] "
                f"Bear={bear_score:.2f}[{bear_txt}] < {self._cfg.min_confidence:.2f}"
            )
            return None

        candidates = self._analyzer.select_candidate_contracts(
            snapshot, spec, opt_type, self._cfg
        )
        if not candidates:
            self.last_diagnostic = f"Stage1={direction.value}({confidence:.2f}) | NoLiquid{opt_type.value}"
            return None

        best: Optional[Tuple[OptionQuote, list[str], Dict[str, object]]] = None
        best_score = -1.0
        rejections: list[str] = []

        for idx, contract in enumerate(candidates):
            opt_bars = option_bars_by_token.get(contract.instrument_token, [])
            ok, stage2_reasons, meta = self._confirm_option_1m_chart(futures_bars_1m, opt_bars)
            if not ok:
                rejections.append(f"{contract.tradingsymbol}:{meta.get('reason', 'Blocked')}")
                continue
            # Prefer closer-to-ATM slightly, and stronger option volume surge
            vol_ratio = float(meta.get("opt_vol_ratio", self._cfg.option_volume_surge_multiplier))
            rank_score = vol_ratio - idx * 0.1
            if rank_score > best_score:
                best_score = rank_score
                best = (contract, stage2_reasons, meta)

        if best is None:
            self.last_diagnostic = (
                f"Stage1={direction.value}({confidence:.2f}) | Stage2: {', '.join(rejections)}"
            )
            return None

        contract, stage2_reasons, meta = best
        entry = contract.ask if contract.ask > 0 else contract.ltp
        stop_loss = round_to_tick(max(0.5, entry * (1.0 - self._cfg.stop_loss_pct / 100.0)))
        trail_trigger = round_to_tick(entry * (1.0 + self._cfg.trailing_trigger_pct / 100.0))

        all_reasons = stage1_reasons + stage2_reasons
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

    def _confirm_option_1m_chart(
        self,
        futures_bars_1m: Sequence[Bar1m],
        option_bars_1m: Sequence[Bar1m],
    ) -> Tuple[bool, list[str], Dict[str, object]]:
        """Validate split volume filter, > VWAP/EMA9/DEMA20/EMA50, and 1m Golden Crossover."""
        if len(option_bars_1m) < 200:
            return False, [], {"reason": f"Warmup({len(option_bars_1m)}<200)"}
        if len(futures_bars_1m) < self._cfg.volume_avg_period + 1:
            return False, [], {"reason": f"FutBars({len(futures_bars_1m)})"}

        # 1. Volume Filter: Option >= surge_mult AND Futures >= surge_mult
        fut_avg_vol = volume_sma(futures_bars_1m, self._cfg.volume_avg_period)
        opt_avg_vol = volume_sma(option_bars_1m, self._cfg.volume_avg_period)
        if not fut_avg_vol or fut_avg_vol <= 0 or not opt_avg_vol or opt_avg_vol <= 0:
            return False, [], {"reason": "ZeroVolAvg"}

        fut_vol_ratio = round(futures_bars_1m[-1].volume / fut_avg_vol, 2)
        opt_vol_ratio = round(option_bars_1m[-1].volume / opt_avg_vol, 2)

        if opt_vol_ratio < self._cfg.option_volume_surge_multiplier:
            return False, [], {"reason": f"OptVol({opt_vol_ratio:.2f}x<{self._cfg.option_volume_surge_multiplier:.1f}x)"}
        if fut_vol_ratio < self._cfg.futures_volume_surge_multiplier:
            return False, [], {"reason": f"FutVol({fut_vol_ratio:.2f}x<{self._cfg.futures_volume_surge_multiplier:.1f}x)"}

        # 2. Option Chart Confirmation: Close > VWAP, > EMA9, > DEMA20, and > EMA50
        opt_closes = [b.close for b in option_bars_1m]
        opt_close = opt_closes[-1]
        opt_vwap = session_vwap(option_bars_1m)
        if opt_vwap is None or opt_close <= opt_vwap:
            return False, [], {"reason": f"<=VWAP({opt_close:.1f}<={opt_vwap})"}

        opt_ema9 = ema_series(opt_closes, 9)
        opt_ema10 = ema_series(opt_closes, 10)
        opt_dema20 = dema_series(opt_closes, 20)
        opt_ema50 = ema_series(opt_closes, 50)
        opt_ema200 = ema_series(opt_closes, 200)

        if opt_close <= opt_ema9[-1]:
            return False, [], {"reason": f"<=EMA9({opt_close:.1f}<={opt_ema9[-1]:.1f})"}
        if opt_close <= opt_dema20[-1]:
            return False, [], {"reason": f"<=DEMA20({opt_close:.1f}<={opt_dema20[-1]:.1f})"}
        if opt_close <= opt_ema50[-1]:
            return False, [], {"reason": f"<=EMA50({opt_close:.1f}<={opt_ema50[-1]:.1f})"}

        # 3. 1-Minute Golden Crossover (Any 1 of EMA10xDEMA20, DEMA20xEMA50, EMA50xEMA200)
        crossover = detect_any_golden_cross(
            opt_ema10,
            opt_dema20,
            opt_ema50,
            opt_ema200,
            lookback_bars=self._cfg.crossover_lookback_bars,
        )
        if crossover is None:
            return False, [], {"reason": f"NoCross({self._cfg.crossover_lookback_bars}m)"}

        reasons = [
            f"OptVol={opt_vol_ratio:.2f}x",
            f"FutVol={fut_vol_ratio:.2f}x",
            "Opt>VWAP&EMA9&DEMA20&EMA50",
            f"Cross={crossover}",
        ]
        meta: Dict[str, object] = {
            "fut_vol_ratio": fut_vol_ratio,
            "opt_vol_ratio": opt_vol_ratio,
            "opt_close": round(opt_close, 2),
            "opt_vwap": opt_vwap,
            "opt_ema9": round(opt_ema9[-1], 2),
            "opt_ema10": round(opt_ema10[-1], 2),
            "opt_dema20": round(opt_dema20[-1], 2),
            "opt_ema50": round(opt_ema50[-1], 2),
            "opt_ema200": round(opt_ema200[-1], 2),
            "crossover_fired": crossover,
        }
        return True, reasons, meta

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
        """
        Update trailing SL (activates 10% trail after +15% profit) and return
        an exit reason if Stop-Loss, Trailing SL, or 1m close < EMA(10) triggers.
        """
        position.current_price = current_ltp
        if current_ltp > position.highest_price:
            position.highest_price = current_ltp

        gain_pct = ((position.highest_price - position.entry_price) / position.entry_price) * 100.0
        if gain_pct >= self._cfg.trailing_trigger_pct:
            position.trailing_active = True
            trailed_sl = round_to_tick(
                position.highest_price * (1.0 - self._cfg.trailing_sl_offset_pct / 100.0)
            )
            if trailed_sl > position.stop_loss:
                position.stop_loss = trailed_sl

        if current_ltp <= position.stop_loss:
            return "TRAILING_SL" if position.trailing_active else "STOP_LOSS"

        if len(option_bars_1m) >= 10:
            opt_closes = [b.close for b in option_bars_1m]
            opt_ema10 = ema_series(opt_closes, 10)[-1]
            if opt_closes[-1] < opt_ema10:
                return "OPT_1M_BELOW_EMA10"

        return None
