# Product Requirements Document (PRD): Zerodha Weekly Option Chain Trading Bot (`Option-Bot`)

**Document Version:** 1.0  
**Last Updated:** 2026-12-01  
**Target Broker:** Zerodha (Kite Connect v3 API)  
**Target Hosting:** Oracle Cloud Infrastructure (OCI Always Free VM with Reserved Static Public IPv4)  

---

## 1. Executive Summary & Objectives

`Option-Bot` is an automated intraday **Option Buying** trading system built in Python for Zerodha Kite Connect v3. It continuously monitors configurable Indian index option chains (`NIFTY`, `SENSEX`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`), pairs **Nearest Active Futures** volume/trend with **Weekly Option Chain** Open Interest (OI) structure, and confirms entries on the **selected option contract's 1-minute chart** using Volume Surge, `VWAP`, `EMA(9)`, and `EMA(10, 20, 50, 200)` Golden Crossovers.

### Primary Goals
1. **Safety First (Paper-to-Live Parity):** Run identical analytics, strategy, and risk logic in Paper Mode (simulated feed or live Kite market data) before enabling real-money Live Mode.
2. **Multi-Underlying Weekly Option Support:** Automatically discover the nearest active weekly option expiry and nearest active futures contract per configured index without manual symbol updates.
3. **High-Confluence Option Buying Entries:** Eliminate low-conviction chop by requiring directional bias + futures/option volume surge + option chart `VWAP`/`EMA(9)`/`EMA(20)` alignment + 1-minute EMA crossover.
4. **Strict Capital & Operational Protection:** Enforce position sizing, exchange freeze-quantity slicing, daily max-loss kill-switch, broker-side resting Stop-Loss orders, EOD square-off (`15:15` IST), and full SQLite WAL audit logging.
5. **SEBI 2026 Static IP Compliance:** Operate cleanly from an Oracle Cloud VM with a Reserved Public IPv4 address whitelisted on Zerodha Kite Connect.

### Non-Goals (Out of Scope for v1)
- Naked or hedged option selling / short straddles / iron condors.
- Multi-day positional / overnight `NRML` carry-forward strategies.
- Automated headless browser scraping of Zerodha passwords/TOTP (violates Kite Connect T&Cs; daily `request_token -> access_token` flow is used instead).
- Multi-user SaaS hosting or web frontend dashboard (CLI + SQLite + `systemd` logs for v1).

---

## 2. Target Environment & External Dependencies

| Component | Requirement | Rationale |
| :--- | :--- | :--- |
| **Broker API Tier** | Zerodha **Kite Connect (Paid, ₹500/month)** | Required for live quotes (`kite.quote`), WebSocket ticks, option chain OI, and `historical_data` (the free *Personal* tier blocks market data). |
| **Static IP (SEBI Rule)** | Dedicated Reserved Static Public IPv4 | Mandatory from April 1, 2026 for live API order placement endpoints on Kite Connect. |
| **Cloud Host** | Oracle Cloud Always Free VM (`ap-mumbai-1` preferred) | Provides free compute + `$0/month` Reserved Public IPv4 with low latency to NSE/BSE. |
| **Runtime** | Python `>= 3.11`, `kiteconnect>=5.0.0`, SQLite (WAL mode) | Lightweight, single-process deterministic execution with zero external DB server overhead. |

---

## 3. High-Level System Architecture

```text
+-----------------------------------------------------------------------------+
|                        Daily Setup & Scheduler (IST)                        |
|   Morning Auth (--auth-url / --exchange-token) | Session 09:20 - 15:15 IST  |
+--------------------------------------+--------------------------------------+
                                       |
                                       v
+-----------------------------------------------------------------------------+
|                      Market Data & Instrument Layer                         |
| - Cached daily NFO/BFO instrument master                                    |
| - Nearest Weekly Expiry Option Chain (±N strikes around ATM)                |
| - Nearest Active Futures Contract (*-FUT) for real index volume & VWAP      |
| - 1-Min Candle Engine: 2–3 day historical warmup + live bar delta updates   |
+--------------------------------------+--------------------------------------+
                                       |
                                       v
+-----------------------------------------------------------------------------+
|                    Analytics & Two-Stage Strategy Engine                    |
| Stage 1: Underlying Bias (Futures/Spot EMA, VWAP, RSI) + Chain (PCR, ΔOI)   |
|          -> Select liquid CE/PE strike passing OI, Vol, Premium, Spread %   |
| Stage 2 (1m Option Bar): Volume Surge (1.5x–2.0x)                           |
|          + Option > VWAP & EMA(9) & EMA(20)                                 |
|          + Any 1 Golden Cross among EMA(10, 20, 50, 200)                    |
+--------------------------------------+--------------------------------------+
                                       |
                                       v
+-----------------------------------------------------------------------------+
|                     Risk Manager & Execution Engine                         |
| - Lot sizing (risk budget, capital cap, freeze_qty slicing)                 |
| - Max open positions, max trades/day, SL cooldown, Daily Loss Kill-Switch   |
| - Paper Mode (slippage + Zerodha charges) OR Live Mode (Marketable LIMIT +  |
|   resting broker-side SL/SL-M order + position reconciliation)              |
+--------------------------------------+--------------------------------------+
                                       |
                                       v
+-----------------------------------------------------------------------------+
|                 SQLite WAL Storage & Operations Telemetry                   |
| - chain_snapshots, candles_1m, signals, orders, positions, daily_metrics    |
+-----------------------------------------------------------------------------+
```

---

## 4. Functional Requirements

### FR-1: Multi-Underlying & Contract Resolution
1. Configurable underlyings via `.env` (`UNDERLYINGS=NIFTY` default; supports `NIFTY`, `SENSEX`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`).
2. Lot sizes and freeze quantities must be configurable via `LOT_SIZE_OVERRIDES` JSON in `.env` so exchange lot revisions require zero code changes.
3. Download and cache exchange instrument dumps (`NFO`, `BFO`) once per calendar day.
4. For each underlying:
   - **Nearest Weekly Expiry:** Filter `CE`/`PE` instruments with `expiry >= today` and select `min(expiry)`.
   - **Nearest Active Futures:** Filter `FUT` instruments with `expiry >= today` and select `min(expiry)` (with optional volume-based rollover check near monthly expiry).

### FR-2: 1-Minute Candle & Volume Data Pipeline
1. **Why Nearest Futures is Used:** Spot index symbols (`NSE:NIFTY 50`, `BSE:SENSEX`) report `volume = 0` in Kite Connect. Real underlying traded volume is fetched from the nearest active Futures contract.
2. **EMA(200) Multi-Day Warmup:** At market open (`09:20` IST), intraday bars are insufficient for `EMA(200)`. Fetch the past 2–3 trading days of `1m` candles via `kite.historical_data(..., interval="minute")` for the nearest Futures contract and shortlisted candidate option contract(s) so `>= 200` closed `1m` bars exist immediately.
3. **Daily VWAP Reset:** Intraday `VWAP` for both Futures and Option contracts **must reset at `09:15` IST each day**, calculated solely from today's `09:15+` `1m` candles.
4. **Live Bar Volume Delta:** When updating live `1m` bars from `kite.quote()` or `KiteTicker`, compute per-minute volume from cumulative day volume: `bar_volume = current_day_volume - day_volume_at_minute_start`.
5. **Closed-Bar Evaluation:** Strategy crossover and volume surge checks evaluate on the **latest closed 1-minute bar** to eliminate intra-minute flicker.

### FR-3: Option Chain Analytics & Strike Selection
1. Fetch spot LTP and `±N` strikes around ATM (`round(spot / strike_step) * strike_step`, default `N=8`) in a single batched `kite.quote()` call.
2. Compute:
   - `PCR (OI)` = Total Put OI / Total Call OI
   - `PCR (Volume)` = Total Put Volume / Total Call Volume
   - Intraday `ΔOI` relative to session baseline OI
   - Resistance wall (highest CE OI strike) and Support wall (highest PE OI strike)
   - Max Pain strike
3. Evaluate all liquid candidate strikes across `CANDIDATE_STRIKE_OFFSETS=0,1,2` (`ATM`, `ATM+50`, `ATM+100` for `CE`; `ATM`, `ATM-50`, `ATM-100` for `PE` on NIFTY) that satisfy:
   - `MIN_OPTION_OI` (default `50,000`)
   - `MIN_OPTION_VOLUME` (default `5,000`)
   - `MIN_OPTION_PREMIUM <= LTP <= MAX_OPTION_PREMIUM` (default `₹20–₹400`)
   - `bid-ask spread % <= MAX_BID_ASK_SPREAD_PCT` (default `2.5%`)

### FR-4: Two-Stage Option Buying Entry Strategy
An entry order is generated only when **Stage 1** and **all three rules in Stage 2** pass:

#### Stage 1: Directional Bias & Candidate Contracts
- **Bullish (`CE`) Bias:** Weighted score from Futures/Spot `EMA(9) > EMA(21)`, `Price > Futures VWAP`, `RSI(14)` in bullish band (`54–78`), `PCR_OI >= 1.05`, and `ΔPut OI > ΔCall OI` (penalized if spot sits directly under the top Call OI resistance wall).
- **Bearish (`PE`) Bias:** Weighted score from Futures/Spot `EMA(9) < EMA(21)`, `Price < Futures VWAP`, `RSI(14)` in bearish band (`22–46`), `PCR_OI <= 0.95`, and `ΔCall OI > ΔPut OI` (penalized if spot sits directly on the top Put OI support wall).
- Bias score must exceed `MIN_CONFIDENCE` (default `0.60`), and valid candidate strikes (`0, +1, +2` steps OTM) are shortlisted via FR-3.

#### Stage 2: 1-Minute Option Contract Confirmation (Mandatory)
On each candidate option contract's closed `1m` chart (`>= 200` bars):
1. **Split Volume Filter:**
   - Compute `AvgVolume(20)` over the **previous 20** closed `1m` bars (`bars[-21:-1]`, excluding the current bar).
   - Require **Option `1m` volume `>= 1.5x`** (`OPTION_VOLUME_SURGE_MULTIPLIER=1.5`) **AND** **Nearest Futures `1m` volume `>= 1.0x`** (`FUTURES_VOLUME_SURGE_MULTIPLIER=1.0`).
2. **Option Chart Confirmation:**
   - `Option Close > Option VWAP` *(anchored at `09:15` IST today)*
   - `Option Close > Option EMA(9)`
   - `Option Close > Option DEMA(20)` *(where `DEMA(20) = 2 * EMA(20) - EMA(EMA(20))`)*
   - `Option Close > Option EMA(50)` *(mandatory guard)*
3. **1-Minute Golden Crossover (`EMA 10`, `DEMA 20`, `EMA 50`, `EMA 200`):**
   - Compute `EMA(10)`, `DEMA(20)`, `EMA(50)`, and `EMA(200)` on the option's `1m` close series.
   - Trigger if **ANY 1** bullish crossover occurs within the configured lookback window (`CROSSOVER_LOOKBACK_BARS`, default `2` closed bars):
     - `EMA(10)` crosses above `DEMA(20)`, **OR**
     - `DEMA(20)` crosses above `EMA(50)`, **OR**
     - `EMA(50)` crosses above `EMA(200)`
   - **Mandatory guards:** Regardless of which crossover fired, `Option Close > DEMA(20)` **and** `Option Close > EMA(50)` must both hold at the entry bar.

### FR-5: Risk Management & Fixed-Lot Position Sizing
1. **Fixed-Lot Sizing:** Trades a user-configured fixed number of lots per entry (`LOTS_PER_TRADE`, default `1`), converted to `quantity = LOTS_PER_TRADE * lot_size`, capped at exchange `freeze_qty` and verified against live Zerodha `available_margin`.
2. **Portfolio Limits:** Enforce `MAX_OPEN_POSITIONS=1` (only 1 open position at a time for NIFTY), max 1 open position per underlying, and `MAX_TRADES_PER_DAY` (default `6`).
3. **Post-SL Cooldown:** Enforce `COOLDOWN_AFTER_SL_SECONDS` (default `300s`) on the underlying/bot after a stop-loss exit.
4. **Daily Max-Loss Kill-Switch:** Continuously compute `realized_pnl + unrealized_pnl`; if `<= -MAX_DAILY_LOSS_INR` (default `-₹5,000`), immediately square off all open positions and halt entries for the rest of the trading day.

### FR-6: Execution, Broker Protection & Exit Rules
1. **Paper Mode Execution:** Simulates fills with configurable slippage (`bps`) and deducts realistic round-trip Zerodha F&O charges (₹20/order brokerage + STT + exchange txn + SEBI + stamp duty + 18% GST).
2. **Live Mode Execution:**
   - Places **marketable `LIMIT`** entry orders (e.g. `ask * (1 + slippage_buffer)`) or `MARKET` (configurable) with unique `tag` (`zbot_entry_<id>`).
   - Immediately places a resting broker-side **`SL` / `SL-M`** sell order at initial Stop-Loss (`-20%`) so capital stays protected on exchange servers if connectivity drops.
   - Polls `kite.order_history()` to capture exact fill `average_price`.
3. **Exit Priority Order (Full Position Exit — No partial booking or hard target):**
   1. **EOD Square-Off (`15:15` IST)** or **Daily Kill-Switch**
   2. **Initial Stop-Loss (`-20%` default) / Trailing Stop-Loss:** Once profit reaches `+15%` (`TRAILING_TRIGGER_PCT=15.0`), activates a `10%` trailing SL (`highest_price * 0.90`) and updates the resting broker `SL` order upward via `kite.modify_order()`. When hit, exits the entire position (`TRAILING_SL` / `BROKER_SL_HIT`).
   3. **1-Minute Candle Close Below `EMA(10)`:** If a closed `1m` candle of the held option closes below `EMA(10)`, cancels the resting broker SL order and exits the full position immediately (`OPT_1M_BELOW_EMA10`).
4. **Idempotency & Reconciliation:** Never blindly retry a timed-out `place_order` without querying `kite.orders()` by `tag` first. Reconcile open positions periodically against `kite.positions()["net"]` to detect manual Kite app exits.

### FR-7: Persistence & CLI
1. Single SQLite database in `WAL` mode (`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;`) storing `chain_snapshots`, `candles_1m`, `signals`, `orders`, `positions`, and `daily_metrics`.
2. CLI commands supporting `--mode paper|live`, `--simulate`, `--live-feed`, `--underlyings`, `--once`, `--cycles`, `--auth-url`, `--exchange-token`, and `--status`.

---

## 5. Non-Functional Requirements

| Category | Requirement |
| :--- | :--- |
| **Kite Rate Limits** | Batch `quote()` calls (`<= 250` symbols/request); throttle `historical_data()` (`<= 3 req/sec`) with in-memory bar caching so only incremental minute bars are fetched after warmup. |
| **Reliability** | Graceful `SIGINT`/`SIGTERM` handling for `systemd`; exponential backoff on HTTP 429/502/503; zero unhandled exceptions crashing the main loop. |
| **Auditability** | Every signal, skipped risk decision, order response, charge, and PnL transition logged to both structured logs and SQLite. |
| **Security** | Secrets (`KITE_API_KEY`, `KITE_API_SECRET`, `KITE_ACCESS_TOKEN`) stored solely in `.env` with `chmod 600`, excluded via `.gitignore`. |
| **Testing** | Automated `pytest` suite with mocked `KiteConnect` SDK and deterministic `SimulatedMarketFeed`, targeting `>= 90%` unit coverage on strategy, 1m candle aggregation, and risk logic. |

---

## 6. Release Roadmap (Epics)

- **Epic 1:** Configuration, Domain Models & SQLite WAL Schema
- **Epic 2:** Zerodha Kite Connect v3 Client, Instrument Master & Nearest Futures/Weekly Expiry
- **Epic 3:** 1-Minute Candle Engine, Multi-Day Warmup, Daily VWAP Reset & Indicators
- **Epic 4:** Option Chain Analytics & Two-Stage Strategy (Volume Surge + Option VWAP/EMA9/20 + Golden Cross)
- **Epic 5:** Risk Manager, Sizing & Daily Loss Kill-Switch
- **Epic 6:** Paper/Live Execution, Resting Broker SL & Position Reconciliation
- **Epic 7:** Orchestrator, Session Scheduler, CLI & Oracle Cloud `systemd` Deployment
