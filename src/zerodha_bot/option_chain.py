"""Option chain analytics: PCR, Max Pain, OI walls, and multi-strike selection."""

from __future__ import annotations

from datetime import date
from typing import List, Optional

from .config import StrategyConfig, UnderlyingSpec
from .models import ChainMetrics, OptionChainSnapshot, OptionQuote, OptionType


def is_expiry_or_minus_one_day(today: date, expiry: date) -> bool:
    """Return True if `today` is the contract's expiry day or 1 trading day before expiry."""
    days_left = (expiry - today).days
    if days_left in (0, 1):
        return True
    # Friday before a Monday expiry (e.g., Tuesday holiday shifted expiry to Monday)
    if today.weekday() == 4 and days_left == 3:
        return True
    return False


class OptionChainAnalyzer:
    """Computes weekly option-chain metrics and selects liquid candidate strikes."""

    def compute_metrics(self, snapshot: OptionChainSnapshot) -> ChainMetrics:
        total_ce_oi = sum(q.oi for q in snapshot.calls.values())
        total_pe_oi = sum(q.oi for q in snapshot.puts.values())
        total_ce_oi_chg = sum(q.oi_change for q in snapshot.calls.values())
        total_pe_oi_chg = sum(q.oi_change for q in snapshot.puts.values())
        total_ce_vol = sum(q.volume for q in snapshot.calls.values())
        total_pe_vol = sum(q.volume for q in snapshot.puts.values())

        pcr_oi = round(total_pe_oi / total_ce_oi, 4) if total_ce_oi > 0 else 1.0
        pcr_vol = round(total_pe_vol / total_ce_vol, 4) if total_ce_vol > 0 else 1.0

        resistance_strike = (
            max(snapshot.calls.values(), key=lambda q: q.oi).strike
            if snapshot.calls
            else snapshot.atm_strike
        )
        support_strike = (
            max(snapshot.puts.values(), key=lambda q: q.oi).strike
            if snapshot.puts
            else snapshot.atm_strike
        )

        max_pain = self._compute_max_pain(snapshot)

        return ChainMetrics(
            underlying=snapshot.underlying,
            expiry=snapshot.expiry,
            spot_price=snapshot.spot_price,
            futures_price=snapshot.futures_price,
            atm_strike=snapshot.atm_strike,
            total_ce_oi=total_ce_oi,
            total_pe_oi=total_pe_oi,
            total_ce_oi_change=total_ce_oi_chg,
            total_pe_oi_change=total_pe_oi_chg,
            total_ce_volume=total_ce_vol,
            total_pe_volume=total_pe_vol,
            pcr_oi=pcr_oi,
            pcr_volume=pcr_vol,
            max_pain_strike=max_pain,
            resistance_strike=resistance_strike,
            support_strike=support_strike,
        )

    @staticmethod
    def _compute_max_pain(snapshot: OptionChainSnapshot) -> float:
        strikes = snapshot.sorted_strikes()
        if not strikes:
            return snapshot.atm_strike

        best_strike = snapshot.atm_strike
        min_payout = float("inf")

        for settle in strikes:
            payout = 0.0
            for strike, call_q in snapshot.calls.items():
                if settle > strike:
                    payout += (settle - strike) * call_q.oi
            for strike, put_q in snapshot.puts.items():
                if settle < strike:
                    payout += (strike - settle) * put_q.oi
            if payout < min_payout:
                min_payout = payout
                best_strike = settle

        return best_strike

    def _passes_liquidity_filters(self, quote: OptionQuote, cfg: StrategyConfig) -> bool:
        if quote.ltp < cfg.min_option_premium or quote.ltp > cfg.max_option_premium:
            return False
        if quote.oi < cfg.min_option_oi:
            return False
        if quote.volume < cfg.min_option_volume:
            return False
        if quote.spread_pct > cfg.max_bid_ask_spread_pct:
            return False
        return True

    def select_candidate_contracts(
        self,
        snapshot: OptionChainSnapshot,
        spec: UnderlyingSpec,
        option_type: OptionType,
        cfg: StrategyConfig,
    ) -> List[OptionQuote]:
        """
        Return all liquid contracts across configured offsets:
        e.g. (0, -1) -> ATM, ATM-50 (1-step ITM) for CE and ATM, ATM+50 (1-step ITM) for PE on NIFTY.
        """
        book = snapshot.calls if option_type == OptionType.CE else snapshot.puts
        if not book:
            return []

        direction_sign = 1 if option_type == OptionType.CE else -1
        selected: List[OptionQuote] = []
        seen_strikes: set[float] = set()

        for step_offset in cfg.candidate_strike_offsets:
            target_strike = snapshot.atm_strike + direction_sign * step_offset * spec.strike_step
            quote = book.get(target_strike)
            if quote is None or target_strike in seen_strikes:
                continue
            if self._passes_liquidity_filters(quote, cfg):
                selected.append(quote)
                seen_strikes.add(target_strike)

        return selected

    def select_contract(
        self,
        snapshot: OptionChainSnapshot,
        spec: UnderlyingSpec,
        option_type: OptionType,
        cfg: StrategyConfig,
    ) -> Optional[OptionQuote]:
        """Return the highest-priority liquid contract (ATM first, then OTM steps)."""
        candidates = self.select_candidate_contracts(snapshot, spec, option_type, cfg)
        return candidates[0] if candidates else None

    def select_spot_range_spike_candidates(
        self,
        snapshot: OptionChainSnapshot,
        spec: UnderlyingSpec,
        cfg: StrategyConfig,
    ) -> List[OptionQuote]:
        """
        Return liquid CE & PE quotes within `±spot_range` of spot whose current LTP
        could have spiked from a `spike_base_min_price..spike_base_max_price` (20-80) base.
        """
        max_dist = cfg.spot_strike_range_by_underlying.get(
            spec.symbol, 200.0 if spec.strike_step <= 50 else 500.0
        )
        max_spiked_ltp = cfg.spike_base_max_price * 2.0
        candidates: List[OptionQuote] = []
        for quote in list(snapshot.calls.values()) + list(snapshot.puts.values()):
            if abs(quote.strike - snapshot.spot_price) > max_dist:
                continue
            if quote.ltp < cfg.spike_base_min_price or quote.ltp > max_spiked_ltp:
                continue
            if quote.oi < cfg.min_option_oi or quote.volume < cfg.min_option_volume:
                continue
            if quote.spread_pct > cfg.max_bid_ask_spread_pct:
                continue
            candidates.append(quote)

        candidates.sort(key=lambda q: (abs(q.strike - snapshot.spot_price), q.option_type.value))
        return candidates
