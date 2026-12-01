# Option-Bot: Epics & Detailed User Stories

This document breaks down [`PRD.md`](PRD.md) into chronological **Epics and Sprints** for step-by-step implementation and independent QA testing. Each user story includes developer specifications, exact formulas/schemas, edge cases, and verifiable acceptance criteria.

---

## Epic 1 (Sprint 0): Configuration, Domain Models & SQLite WAL Database

### US0.1: Environment Configuration & Multi-Underlying Registry
* **Story:** As a Developer, I want a typed configuration loader and multi-underlying registry so that underlyings, lot sizes, risk limits, and strategy thresholds can be updated via `.env` without editing source code.
* **Developer Specification:**
  * Implement `UnderlyingSpec` (`symbol`, `spot_symbol`, `fo_exchange`, `fo_name`, `strike_step`, `lot_size`, `freeze_qty`, `weekly_expiry_weekday`).
  * Pre-register `NIFTY` (`NFO`, step `50`), `SENSEX` (`BFO`, step `100`), `BANKNIFTY` (`NFO`, step `100`), `FINNIFTY` (`NFO`, step `50`), and `MIDCPNIFTY` (`NFO`, step `25`).
  * Parse `LOT_SIZE_OVERRIDES` JSON from `.env` to override any underlying's `lot_size` at runtime.
  * Support `BotMode` (`paper`, `live`), `ProductType` (`MIS`, `NRML`), `VOLUME_SURGE_MULTIPLIER` (`1.5`–`2.0`), `VOLUME_SURGE_SOURCE` (`both|futures|option`), `CROSSOVER_LOOKBACK_BARS` (default `2`), `USE_MARKETABLE_LIMIT`, `ENABLE_BROKER_SL_ORDER`.
* **Acceptance Criteria (QA):**
  * Loading a `.env` with `UNDERLYINGS=NIFTY,SENSEX` and `LOT_SIZE_OVERRIDES={"NIFTY": 50}` returns `cfg.underlying_specs["NIFTY"].lot_size == 50`.
  * Passing an unknown underlying symbol raises a clear `ValueError` listing supported symbols.
  * `BOT_MODE=live` combined with `USE_SIMULATED_FEED=true` is rejected on startup before entering the trading loop.

### US0.2: SQLite WAL Database Initialization
* **Story:** As a Database Administrator, I want SQLite initialized in Write-Ahead Logging (WAL) mode with busy timeouts so that concurrent reads (`--status` queries) and high-frequency writes never raise `SQLITE_BUSY`.
* **Developer Specification:**
  * Initialize SQLite connection with `PRAGMA journal_mode=WAL;` and `PRAGMA busy_timeout=5000;` and `PRAGMA foreign_keys=ON;`.
  * Ensure parent directories for `DB_PATH` are auto-created.
* **Acceptance Criteria (QA):**
  * Querying `PRAGMA journal_mode;` returns `wal`.
  * Querying `PRAGMA busy_timeout;` returns `5000`.

### US0.3: `candles_1m` & `chain_snapshots` Telemetry Tables
* **Story:** As a Developer, I want persistent `candles_1m` and `chain_snapshots` tables so that 1-minute Futures/Option bars and option chain metrics can be audited and replayed after restarts.
* **Developer Specification & Schema:**
  * **`candles_1m`** (Composite Primary Key: `(tradingsymbol, exchange, bar_start)`):
    * `tradingsymbol` (`TEXT NOT NULL`): e.g., `NIFTY26DECFUT` or `NIFTY26DEC0324350CE`.
    * `exchange` (`TEXT NOT NULL`): `NFO` or `BFO`.
    * `instrument_role` (`TEXT NOT NULL`): `FUTURES` or `OPTION`.
    * `bar_start` (`TEXT NOT NULL`): ISO-8601 minute boundary (`YYYY-MM-DDTHH:MM:00`).
    * `open`, `high`, `low`, `close` (`REAL NOT NULL`).
    * `volume` (`INTEGER NOT NULL`): Per-minute bar volume (NOT cumulative day volume).
    * `oi` (`INTEGER NOT NULL DEFAULT 0`).
    * *Update Logic:* Upserted on current forming minute; finalized once minute closes.
  * **`chain_snapshots`** (`id INTEGER PRIMARY KEY AUTOINCREMENT`):
    * `ts`, `underlying`, `expiry`, `spot_price`, `futures_price`, `atm_strike`, `pcr_oi`, `pcr_volume`, `max_pain_strike`, `resistance_strike`, `support_strike`.
* **Acceptance Criteria (QA):**
  * Re-inserting the same `(tradingsymbol, exchange, bar_start)` updates the existing row without duplicating candles.
  * Querying `candles_1m` ordered by `bar_start ASC` returns strictly chronological 1-minute bars.

### US0.4: `signals`, `orders`, and `positions` Audit Tables
* **Story:** As a Trader & QA Tester, I want complete persistence for signals, broker orders, and position lifecycles so that open positions survive restarts and daily PnL includes Zerodha charges.
* **Developer Specification & Schema:**
  * **`signals`**: `id`, `ts`, `underlying`, `direction`, `tradingsymbol`, `strike`, `option_type`, `entry_price`, `stop_loss`, `target`, `confidence`, `reason`, `metadata_json` (stores `ema10`, `ema20`, `ema50`, `ema200`, `opt_ema9`, `opt_vwap`, `vol_ratio`, `crossover_fired`, `fut_vol_ratio`, `pcr_oi`).
  * **`orders`**: `order_id` (`PRIMARY KEY`), `ts`, `tradingsymbol`, `side`, `order_type`, `quantity`, `average_price`, `status`, `mode`, `tag`, `message`.
  * **`positions`**: `position_id` (`PRIMARY KEY`), `underlying`, `tradingsymbol`, `exchange`, `expiry`, `strike`, `option_type`, `quantity`, `lot_size`, `entry_price`, `current_price`, `stop_loss`, `target`, `highest_price`, `trailing_active`, `broker_sl_order_id` (`TEXT`), `opened_at`, `entry_order_id`, `reason`, `closed_at`, `exit_price`, `exit_reason`, `realized_pnl`, `charges`, `mode`.
* **Acceptance Criteria (QA):**
  * Restarting the bot reloads all rows where `closed_at IS NULL AND mode = current_mode`.
  * Daily summary accurately sums `realized_pnl` and `charges` for `closed_at LIKE 'YYYY-MM-DD%'`.

---

## Epic 2 (Sprint 1): Zerodha Kite Connect Integration, Nearest Futures & Weekly Expiry

### US1.1: Daily Kite Connect Authentication Helper
* **Story:** As an Operator, I want CLI helpers to generate the Zerodha login URL and exchange `request_token` for `access_token` so that daily authentication takes under 30 seconds.
* **Developer Specification:**
  * `--auth-url` calls `KiteConnect(api_key).login_url()` and prints it.
  * `--exchange-token <TOKEN>` calls `generate_session(request_token, api_secret)` and prints `KITE_ACCESS_TOKEN=<token>`.
  * On live startup, call `kite.margins()` to verify the token is valid; fail fast with an actionable error message if `TokenException` occurs.
* **Acceptance Criteria (QA):**
  * Missing `KITE_API_KEY` or expired `KITE_ACCESS_TOKEN` exits with non-zero status and clear log message before scanning markets.

### US1.2: Daily Exchange Instrument Dump & Local Cache
* **Story:** As a Developer, I want `NFO` and `BFO` instruments downloaded once per calendar day and cached to disk so that the bot does not download multi-megabyte CSVs on every cycle.
* **Developer Specification:**
  * Check `instruments_{EXCHANGE}_{YYYY-MM-DD}.json` in `INSTRUMENTS_CACHE_DIR`.
  * If absent, fetch `kite.instruments(exchange)`, normalize `expiry` dates to ISO strings, and save atomically.
* **Acceptance Criteria (QA):**
  * First call per day calls `kite.instruments("NFO")` once; subsequent calls on the same date read from local JSON cache (`0` extra network calls).

### US1.3: Nearest Weekly Expiry & Nearest Active Futures Discovery
* **Story:** As a Trader, I want the bot to automatically select the nearest active weekly option expiry and nearest active futures contract for any configured underlying.
* **Developer Specification:**
  * **Weekly Option Expiry:** Filter `name == spec.fo_name`, `instrument_type in {"CE", "PE"}`, `expiry >= today`. Select `nearest_expiry = min(expiry)`. Extract all CE and PE strikes within `[atm - N*step, atm + N*step]`.
  * **Nearest Futures Contract:** Filter `name == spec.fo_name`, `instrument_type == "FUT"`, `expiry >= today`. Select `min(expiry)` (e.g., `NIFTY26DECFUT`, `SENSEX26DECFUT`).
* **Acceptance Criteria (QA):**
  * Given mock instruments with expired yesterday contracts, today's expiry, and next week's expiry, only today's expiry is selected for options.
  * Given mock futures for current month and next month, the current month `FUT` token and `tradingsymbol` are returned.

### US1.4: Batched Quote Fetching & Intraday OI Delta Tracking
* **Story:** As a Developer, I want all option strikes, spot, and nearest futures fetched in batched `kite.quote()` calls with session-baseline OI tracking.
* **Developer Specification:**
  * Chunk `quote()` calls to `<= 250` keys per request.
  * Parse `last_price`, `oi`, `volume` (cumulative day volume), and `depth.buy[0].price` / `depth.sell[0].price`.
  * Maintain `baseline_oi[tradingsymbol]` on first sight in session so `oi_change = current_oi - baseline_oi`.
* **Acceptance Criteria (QA):**
  * Missing `depth` entries safely default `bid=0.0, ask=0.0` without `IndexError`.
  * Second quote for the same symbol computes exact `oi_change` delta.

### US1.5: Simulated Market Feed Parity (Offline Paper Testing)
* **Story:** As a QA Tester, I want a deterministic `SimulatedMarketFeed` generating realistic spot, nearest futures (with volume), and weekly option chain `1m` bars so that I can test the entire bot offline 24/7.
* **Developer Specification:**
  * Generates `>= 220` historical `1m` bars for both Futures and ATM-area option contracts so `EMA(200)` and `Golden Crossover` scenarios can be tested deterministically using a fixed PRNG seed or injected price series.
* **Acceptance Criteria (QA):**
  * Running `SimulatedMarketFeed` produces valid `1m` Futures bars with `volume > 0`, `1m` Option bars (`>= 200`), and `OptionChainSnapshot` with realistic bid/ask/OI.

---

## Epic 3 (Sprint 2): 1-Minute Candle Engine, Multi-Day Warmup & Indicators

### US2.1: Multi-Day 1-Minute Historical Backfill (Futures & Candidate Options)
* **Story:** As a Trader, I want the bot to backfill 2–3 trading days of 1-minute candles for Nearest Futures and candidate Option contracts so that `EMA(200)` is accurate right from `09:20` IST.
* **Developer Specification:**
  * Maintain a per-instrument `1m` bar cache (`dict[int, list[Bar1m]]`).
  * On first inspection of a `FUT` or candidate `CE`/`PE` `instrument_token`, call `kite.historical_data(token, now - 3 days, now, "minute")` (rate-limited `<= 3 calls/sec`).
  * Keep the latest `300` closed `1m` bars in memory and persist to `candles_1m`.
* **Acceptance Criteria (QA):**
  * At `09:20` IST with 3-day backfill enabled, `len(bars) >= 200` so `EMA(200)` computes immediately.
  * Calling `ensure_warmup(token)` a second time does NOT re-call `historical_data` for the same token.

### US2.2: Live 1-Minute Bar Aggregator & Cumulative Volume Delta
* **Story:** As a Developer, I want live `quote()` / `KiteTicker` updates converted into accurate 1-minute OHLCV candles by subtracting cumulative day volume at minute boundaries.
* **Developer Specification:**
  * Kite `quote()["volume"]` is cumulative for the trading day.
  * Track `day_vol_at_minute_start` for the active minute bucket `ts.replace(second=0, microsecond=0)`.
  * Current forming minute volume = `max(0, curr_day_vol - day_vol_at_minute_start)`.
  * When clock rolls to the next minute, finalize the previous bar as **closed** (`closed_bars[-1]`) and reset `day_vol_at_minute_start = curr_day_vol`.
* **Edge Cases:**
  * Handle day-volume reset across midnight / new session (`curr_day_vol < prev_day_vol`).
  * Never treat an unclosed, forming minute bar as closed for crossover/volume-surge evaluation.
* **Acceptance Criteria (QA):**
  * Given 3 ticks within `10:05:05`, `10:05:30`, `10:05:55` with cumulative volumes `1000`, `1400`, `1900`, and a `10:06:02` tick with `2100`, the finalized `10:05` candle has `volume == 900` (if `start_vol=1000`) and OHLC reflecting exact tick high/low/close.

### US2.3: Session-Anchored Intraday VWAP (09:15 IST Reset)
* **Story:** As a Trader, I want Option and Futures `VWAP` computed strictly from today's `09:15` IST candles onward so that yesterday's prices never pollute today's `VWAP`.
* **Developer Specification:**
  * Filter `bars_today = [b for b in bars if b.timestamp.date() == current_session_date and b.timestamp.time() >= time(9, 15)]`.
  * `typical_price = (b.high + b.low + b.close) / 3.0`.
  * `vwap = sum(typical_price * b.volume) / sum(b.volume)` (return `None` if `sum(b.volume) == 0` or `bars_today` is empty).
* **Acceptance Criteria (QA):**
  * Given 200 bars spanning yesterday and today, `VWAP` ignores all bars before `09:15` today and matches manual calculation on today's bars to 2 decimal places.

### US2.4: EMA(9, 10, 20, 50, 200), Wilder RSI(14) & Volume SMA(20)
* **Story:** As a Developer, I want deterministic indicator functions for multi-EMA calculation, RSI, and prior-20-bar volume average.
* **Developer Specification:**
  * `ema_series(closes, period)` using `k = 2 / (period + 1)` for `period` in `{9, 10, 20, 50, 200}`.
  * `volume_sma(bars, period=20)`: average of `bars[-(period+1):-1]` (strictly **excluding** the evaluation bar `bars[-1]` so a volume spike does not inflate its own baseline).
  * `rsi(closes, 14)`: Wilder's smoothed RSI.
* **Acceptance Criteria (QA):**
  * `ema_series` returns `[]` if input is empty; for `len(bars) < 200`, `EMA(200)` readiness check returns `False`.
  * `volume_sma` on `[100]*20 + [300]` returns `100.0`, giving `volume_ratio = 3.0`.

---

## Epic 4 (Sprint 3): Option Chain Analytics & Two-Stage Strategy Engine

### US3.1: Option Chain Metrics (PCR, OI Walls, Max Pain)
* **Story:** As a Trader, I want real-time PCR, OI buildup, Support/Resistance walls, and Max Pain calculated per snapshot.
* **Acceptance Criteria (QA):**
  * `pcr_oi == total_pe_oi / total_ce_oi`; `resistance_strike` equals the CE strike with maximum OI; `support_strike` equals the PE strike with maximum OI; `max_pain_strike` minimizes total writer payout across snapshot strikes.

### US3.2: Multi-Strike Candidate Selection (`ATM`, `ATM±50`, `ATM±100`) & Spread Guard
* **Story:** As a Trader, I want the bot to evaluate all liquid strikes across `ATM`, `ATM+1*step`, `ATM+2*step` for `CE` (and `ATM`, `ATM-1*step`, `ATM-2*step` for `PE`) that pass OI, volume, premium bounds, and bid-ask spread checks.
* **Acceptance Criteria (QA):**
  * For `NIFTY` at `ATM=24350`, `CE` candidates check `24350, 24400, 24450` and `PE` candidates check `24350, 24300, 24250`. Any strike failing spread/liquidity is skipped without blocking valid neighbor strikes.

### US3.3: Stage 1 Directional Bias (Futures/Spot + Option Chain)
* **Story:** As a Trader, I want Stage 1 to determine whether to look for `CE` or `PE` entries using Futures/Spot trend and Option Chain OI flow.
* **Developer Specification:**
  * Score Bullish (`CE`) and Bearish (`PE`) using `EMA(9)/EMA(21)`, `Price vs Futures VWAP`, `RSI(14)`, `PCR_OI`, `ΔOI`, and OI wall proximity penalty.
  * Require `score >= MIN_CONFIDENCE`.
* **Acceptance Criteria (QA):**
  * Sideways/conflicting metrics with score `< 0.60` return no bias (`None`).

### US3.4: Stage 2 Entry — Split Volume + Option `> VWAP / EMA9 / DEMA20 / EMA50` + 1-Min Golden Crossover
* **Story:** As a Trader, I want the bot to enter a trade **only when** Option volume `>= 1.5x`, Futures volume `>= 1.0x`, Option `> VWAP` & `> EMA(9)` & `> DEMA(20)` & `> EMA(50)`, and **any 1** bullish 1-minute crossover (`EMA10xDEMA20`, `DEMA20xEMA50`, or `EMA50xEMA200`) confirm on the closed 1-minute option bar.
* **Developer Specification:**
  * Require `len(option_1m_closed_bars) >= 200` and `len(futures_1m_closed_bars) >= 21`.
  * **Check 1 — Split Volume Filter:**
    * Option surge: `opt_bar[-1].volume >= 1.5 * opt_avg_vol_20`
    * Futures baseline: `fut_bar[-1].volume >= 1.0 * fut_avg_vol_20`
  * **Check 2 — Option Chart Confirmation:**
    * `opt_close > opt_vwap`, `> opt_ema9[-1]`, `> opt_dema20[-1]`, and `> opt_ema50[-1]`.
  * **Check 3 — 1-Minute Golden Crossover (Any 1 Trigger):**
    * Over the last `k = CROSSOVER_LOOKBACK_BARS` closed bars, check if **any** of `(EMA10, DEMA20)`, `(DEMA20, EMA50)`, or `(EMA50, EMA200)` crossed bullishly while `opt_close > opt_dema20[-1]` and `opt_close > opt_ema50[-1]`.
* **Acceptance Criteria (QA):**
  * Passes when Futures vol is `1.1x` (`>= 1.0x`) and Option vol is `1.6x` (`>= 1.5x`) with `EMA10xDEMA20` and `> DEMA20 & > EMA50`.
  * Blocked if Option `Close <= DEMA(20)`, `Close <= EMA(50)`, `Close <= VWAP`, Option vol `< 1.5x`, or Futures vol `< 1.0x`.

### US3.5: 10% Trailing Stop-Loss (Post `+15%`) & 1m `EMA(10)` Close Full Exit
* **Story:** As a Trader, I want the bot to trail the full position with a `10%` SL once profit hits `+15%`, or exit the full position immediately if a closed `1m` option candle closes below `EMA(10)`.
* **Acceptance Criteria (QA):**
  * Entry `₹100`, initial SL `₹80` (`-20%`). Price hits `₹115` (`+15%`) -> `trailing_active=True`, SL moves to `₹103.50` (`115 * 0.90`).
  * Price hits `₹140` -> SL moves to `₹126.00`. Price drops to `₹125.00` -> full exit `"TRAILING_SL"`.
  * Closed `1m` option bar closes `< EMA(10)` -> full exit `"OPT_1M_BELOW_EMA10"`.

---

## Epic 5 (Sprint 4): Risk Management, Sizing & Daily Loss Kill-Switch

### US4.1: Fixed-Lot Position Sizing & Freeze Quantity Guard
* **Story:** As a Risk Manager, I want each trade sized directly from `LOTS_PER_TRADE` (`quantity = LOTS_PER_TRADE * lot_size`), capped by exchange `freeze_qty` and verified against available margin.
* **Acceptance Criteria (QA):**
  * With `LOTS_PER_TRADE=3` on `NIFTY` (`lot_size=75`), returned `quantity == 225`.
  * If live `available_margin < entry_price * quantity`, entry is rejected (`quantity=0`).

### US4.2: Single Open Position, Duplicate Underlying & Cooldown Guards
* **Story:** As a Risk Manager, I want at most `1` open position at a time (`MAX_OPEN_POSITIONS=1`), no duplicate underlying entries, a daily trade cap, and a cooldown after Stop-Loss.
* **Acceptance Criteria (QA):**
  * Second signal for `NIFTY` while a `NIFTY` position is open is rejected.
  * Signal within `COOLDOWN_AFTER_SL_SECONDS` of a `STOP_LOSS` or `TRAILING_SL` exit is rejected.

### US4.3: Daily Max-Loss Kill-Switch
* **Story:** As a Risk Manager, I want all open positions squared off and further entries blocked if combined realized + unrealized daily loss hits `-MAX_DAILY_LOSS_INR`.
* **Acceptance Criteria (QA):**
  * When `realized_pnl + unrealized_pnl <= -MAX_DAILY_LOSS_INR`, all open positions close with reason `"DAILY_KILL_SWITCH"` and subsequent signals are blocked until the next trading day.

---

## Epic 6 (Sprint 5): Paper & Live Execution, Broker SL & Reconciliation

### US5.1: Paper Execution with Slippage & Zerodha Charge Estimation
* **Story:** As a Trader, I want paper fills to include realistic slippage and exact Zerodha F&O charges (brokerage, STT, exchange txn, SEBI, stamp, GST) so paper PnL reflects reality.
* **Acceptance Criteria (QA):**
  * Paper net PnL equals `(sell_price - buy_price) * qty - charges`.

### US5.2: Live Entry Execution via Marketable LIMIT Order
* **Story:** As a Trader, I want live entry orders placed as marketable `LIMIT` orders (`ask * (1 + buffer)`) to prevent freak-tick slippage in weekly options.
* **Developer Specification:**
  * Place `LIMIT` buy at `round_to_tick(ask * (1 + SLIPPAGE_BUFFER_PCT / 100), 0.05)`.
  * Poll `kite.order_history(order_id)` up to timeout (e.g. `5s`); if still `OPEN` and unfilled, cancel and skip rather than chasing illiquid spikes.
* **Acceptance Criteria (QA):**
  * Mocked Kite `place_order` receives `order_type="LIMIT"`, `price` rounded to `0.05` tick size, and `tag` <= 20 chars.

### US5.3: Resting Broker-Side SL-M / SL Order & Trailing Modification
* **Story:** As a Trader, I want a resting broker-side protective Stop-Loss order placed immediately after live entry and modified upward as trailing SL moves up, so my capital is protected even if my server loses internet.
* **Developer Specification:**
  * On live entry fill, place `SELL` `SL` / `SL-M` order at `stop_loss` price and store `broker_sl_order_id` on `Position`.
  * When trailing SL advances, call `kite.modify_order(variety="regular", order_id=broker_sl_order_id, trigger_price=new_sl, price=...)`.
  * Before placing a `TARGET_HIT` / `EOD_SQUARE_OFF` / `DAILY_KILL_SWITCH` exit order, cancel `broker_sl_order_id` first and verify cancellation to avoid accidental double-sell (turning long into naked short!).
* **Acceptance Criteria (QA):**
  * In unit tests with mocked Kite SDK, target exit cancels `broker_sl_order_id` *before* submitting the exit `SELL` order.
  * If `broker_sl_order_id` is already `COMPLETE` (broker SL triggered between polls), bot marks position closed instead of placing a duplicate `SELL`.

### US5.4: Idempotent Order Submission & `kite.positions()` Reconciliation
* **Story:** As a Developer, I want order timeout recovery and periodic position reconciliation with Zerodha so network glitches or manual Kite app exits never leave the bot out of sync.
* **Acceptance Criteria (QA):**
  * If a manual exit is detected in `kite.positions()["net"]` (`quantity == 0` for tracked symbol), bot closes the local position in SQLite (`exit_reason="MANUAL_OR_BROKER_EXIT"`) and cancels any orphan SL order.

---

## Epic 7 (Sprint 6): Orchestrator, Market Scheduler, CLI & Deployment Readiness

### US6.1: IST Market Hours Scheduler & EOD Square-Off
* **Story:** As an Operator, I want the bot to run only during NSE/BSE market hours (`09:20`–`15:15` IST, Mon–Fri), stop new entries after `14:45` IST, and square off all open `NRML` positions at `15:15` IST.
* **Acceptance Criteria (QA):**
  * Signals after `14:45` IST do not open new trades.
  * Open positions at `>= 15:15` IST close immediately with `"EOD_SQUARE_OFF"`.

### US6.2: CLI Entrypoint & Operational Commands
* **Story:** As an Operator, I want clean CLI flags (`--mode`, `--simulate`, `--live-feed`, `--underlyings`, `--once`, `--cycles`, `--auth-url`, `--exchange-token`, `--status`) for both local testing and Oracle Cloud `systemd` execution.
* **Acceptance Criteria (QA):**
  * `--status` prints today's JSON summary (`trades_opened`, `trades_closed`, `open_positions`, `realized_pnl`, `total_charges`) and recent positions without placing trades.

### US6.3: End-to-End Acceptance Test Suite
* **Story:** As a QA Tester, I want an automated `pytest` regression suite covering indicators, `1m` volume-delta bar aggregation, daily VWAP reset, golden crossover any-1 + `> EMA(20)` rules, risk kill-switch, broker SL lifecycle, and mocked Kite integration.
* **Acceptance Criteria (QA):**
  * Running `pytest` passes 100% of unit and integration tests offline with zero external network calls.
