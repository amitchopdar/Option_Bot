"""Tests for option chain analytics and strike selection."""

from datetime import date, datetime

from zerodha_bot.config import DEFAULT_UNDERLYINGS, StrategyConfig
from zerodha_bot.models import OptionChainSnapshot, OptionQuote, OptionType
from zerodha_bot.option_chain import OptionChainAnalyzer


def _make_quote(
    strike: float,
    opt_type: OptionType,
    ltp: float,
    oi: int,
    oi_change: int,
    volume: int = 25000,
    spread: float = 0.5,
) -> OptionQuote:
    return OptionQuote(
        tradingsymbol=f"NIFTY26DEC{int(strike)}{opt_type.value}",
        instrument_token=int(strike) + (1 if opt_type == OptionType.CE else 2),
        exchange="NFO",
        underlying="NIFTY",
        expiry=date(2026, 12, 3),
        strike=strike,
        option_type=opt_type,
        lot_size=75,
        ltp=ltp,
        bid=max(0.05, ltp - spread / 2),
        ask=ltp + spread / 2,
        oi=oi,
        oi_change=oi_change,
        volume=volume,
    )


def test_chain_metrics_pcr_walls_and_max_pain() -> None:
    calls = {
        24300.0: _make_quote(24300.0, OptionType.CE, 150.0, oi=200_000, oi_change=10_000),
        24350.0: _make_quote(24350.0, OptionType.CE, 115.0, oi=350_000, oi_change=25_000),
        24400.0: _make_quote(24400.0, OptionType.CE, 85.0, oi=600_000, oi_change=50_000),
    }
    puts = {
        24300.0: _make_quote(24300.0, OptionType.PE, 80.0, oi=700_000, oi_change=90_000),
        24350.0: _make_quote(24350.0, OptionType.PE, 110.0, oi=450_000, oi_change=60_000),
        24400.0: _make_quote(24400.0, OptionType.PE, 145.0, oi=180_000, oi_change=15_000),
    }
    snap = OptionChainSnapshot(
        underlying="NIFTY",
        spot_price=24352.0,
        futures_price=24365.0,
        expiry=date(2026, 12, 3),
        atm_strike=24350.0,
        timestamp=datetime.now(),
        calls=calls,
        puts=puts,
    )
    analyzer = OptionChainAnalyzer()
    metrics = analyzer.compute_metrics(snap)

    assert metrics.total_ce_oi == 1_150_000
    assert metrics.total_pe_oi == 1_330_000
    assert metrics.pcr_oi > 1.1
    assert metrics.resistance_strike == 24400.0
    assert metrics.support_strike == 24300.0
    assert metrics.max_pain_strike == 24350.0


def test_select_contract_respects_spread_and_liquidity_filters() -> None:
    calls = {
        24350.0: _make_quote(
            24350.0, OptionType.CE, 120.0, oi=500_000, oi_change=20_000, volume=40_000, spread=10.0
        ),
        24400.0: _make_quote(
            24400.0, OptionType.CE, 90.0, oi=500_000, oi_change=20_000, volume=40_000, spread=0.8
        ),
    }
    snap = OptionChainSnapshot(
        underlying="NIFTY",
        spot_price=24350.0,
        futures_price=24360.0,
        expiry=date(2026, 12, 3),
        atm_strike=24350.0,
        timestamp=datetime.now(),
        calls=calls,
        puts={},
    )
    cfg = StrategyConfig(candidate_strike_offsets=(0, 1, 2), max_bid_ask_spread_pct=2.0)
    picked = OptionChainAnalyzer().select_contract(
        snap, DEFAULT_UNDERLYINGS["NIFTY"], OptionType.CE, cfg
    )
    assert picked is not None
    assert picked.strike == 24400.0


def test_select_candidate_contracts_ce_and_pe_offsets() -> None:
    calls = {
        24350.0: _make_quote(24350.0, OptionType.CE, 130.0, oi=500_000, oi_change=20_000),
        24400.0: _make_quote(24400.0, OptionType.CE, 95.0, oi=500_000, oi_change=20_000),
        24450.0: _make_quote(24450.0, OptionType.CE, 65.0, oi=500_000, oi_change=20_000),
        24500.0: _make_quote(24500.0, OptionType.CE, 40.0, oi=500_000, oi_change=20_000),
    }
    puts = {
        24350.0: _make_quote(24350.0, OptionType.PE, 125.0, oi=500_000, oi_change=20_000),
        24300.0: _make_quote(24300.0, OptionType.PE, 90.0, oi=500_000, oi_change=20_000),
        24250.0: _make_quote(24250.0, OptionType.PE, 60.0, oi=500_000, oi_change=20_000),
        24200.0: _make_quote(24200.0, OptionType.PE, 35.0, oi=500_000, oi_change=20_000),
    }
    snap = OptionChainSnapshot(
        underlying="NIFTY",
        spot_price=24350.0,
        futures_price=24360.0,
        expiry=date(2026, 12, 3),
        atm_strike=24350.0,
        timestamp=datetime.now(),
        calls=calls,
        puts=puts,
    )
    cfg = StrategyConfig(candidate_strike_offsets=(0, 1, 2))
    analyzer = OptionChainAnalyzer()
    ce_list = analyzer.select_candidate_contracts(snap, DEFAULT_UNDERLYINGS["NIFTY"], OptionType.CE, cfg)
    pe_list = analyzer.select_candidate_contracts(snap, DEFAULT_UNDERLYINGS["NIFTY"], OptionType.PE, cfg)

    assert [q.strike for q in ce_list] == [24350.0, 24400.0, 24450.0]
    assert [q.strike for q in pe_list] == [24350.0, 24300.0, 24250.0]

    # Default StrategyConfig selects ATM + 1-step ITM only (ATM-50 for CE, ATM+50 for PE)
    calls[24300.0] = _make_quote(24300.0, OptionType.CE, 165.0, oi=500_000, oi_change=20_000)
    puts[24400.0] = _make_quote(24400.0, OptionType.PE, 160.0, oi=500_000, oi_change=20_000)
    default_cfg = StrategyConfig()
    assert default_cfg.candidate_strike_offsets == (0, -1)
    assert [
        q.strike
        for q in analyzer.select_candidate_contracts(snap, DEFAULT_UNDERLYINGS["NIFTY"], OptionType.CE, default_cfg)
    ] == [24350.0, 24300.0]
    assert [
        q.strike
        for q in analyzer.select_candidate_contracts(snap, DEFAULT_UNDERLYINGS["NIFTY"], OptionType.PE, default_cfg)
    ] == [24350.0, 24400.0]
