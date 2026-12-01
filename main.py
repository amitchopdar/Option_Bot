"""CLI entrypoint for the Zerodha weekly option chain trading bot (Option-Bot)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from zerodha_bot.bot import IST, TradingBot
from zerodha_bot.config import load_config
from zerodha_bot.kite_adapter import KiteConnectClient
from zerodha_bot.models import BotMode
from zerodha_bot.storage import BotStorage
from zerodha_bot.telegram_control import extract_request_token, update_env_key


def configure_logging(level_name: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Option-Bot: Zerodha Weekly Option Chain Automated Trading Bot"
    )
    parser.add_argument(
        "--env",
        default=str(PROJECT_ROOT / ".env"),
        help="Path to .env configuration file",
    )
    parser.add_argument(
        "--mode",
        choices=["paper", "live"],
        default=None,
        help="Override BOT_MODE (paper or live)",
    )
    parser.add_argument(
        "--underlyings",
        default=None,
        help="Comma-separated underlyings, e.g. NIFTY,SENSEX",
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Force simulated market feed (works offline/after-hours)",
    )
    parser.add_argument(
        "--live-feed",
        action="store_true",
        help="Use live Kite Connect market feed even in paper mode",
    )
    parser.add_argument(
        "--ignore-market-hours",
        action="store_true",
        help="Run outside 09:20-15:15 IST (useful for simulated testing)",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=None,
        help="Number of polling cycles to execute before exiting (default: run continuously)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan/trade cycle and exit",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Override polling interval in seconds",
    )
    parser.add_argument(
        "--auth-url",
        action="store_true",
        help="Print Zerodha Kite login URL for your KITE_API_KEY and exit",
    )
    parser.add_argument(
        "--exchange-token",
        default=None,
        help="Exchange a Kite request_token for a daily access_token and exit",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show today's PnL summary and recent positions from SQLite",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    overrides: Dict[str, str] = {}
    if args.mode:
        overrides["BOT_MODE"] = args.mode
    if args.underlyings:
        overrides["UNDERLYINGS"] = args.underlyings
    if args.simulate:
        overrides["USE_SIMULATED_FEED"] = "true"
    if args.live_feed:
        overrides["USE_SIMULATED_FEED"] = "false"
    if args.ignore_market_hours:
        overrides["RESPECT_MARKET_HOURS"] = "false"
    if args.interval is not None:
        overrides["POLL_INTERVAL_SECONDS"] = str(args.interval)

    cfg = load_config(Path(args.env), overrides=overrides)
    configure_logging(cfg.log_level)

    if args.auth_url:
        if not cfg.kite_api_key:
            print("Error: KITE_API_KEY is not set in .env or environment.", file=sys.stderr)
            return 1
        print(KiteConnectClient.generate_login_url(cfg.kite_api_key))
        return 0

    if args.exchange_token:
        if not cfg.kite_api_key or not cfg.kite_api_secret:
            print(
                "Error: KITE_API_KEY and KITE_API_SECRET must be set to exchange request_token.",
                file=sys.stderr,
            )
            return 1
        req_tok = extract_request_token(args.exchange_token) or args.exchange_token.strip()
        access_token = KiteConnectClient.exchange_request_token(
            cfg.kite_api_key, cfg.kite_api_secret, req_tok
        )
        env_file = Path(args.env)
        if env_file.exists():
            update_env_key(env_file, "KITE_ACCESS_TOKEN", access_token)
        print(f"KITE_ACCESS_TOKEN={access_token}")
        return 0

    if args.status:
        store = BotStorage(cfg.db_path)
        try:
            today = datetime.now(IST).date()
            summary = store.get_daily_summary(today, cfg.mode.value)
            recent = store.list_recent_positions(limit=10)
            print(json.dumps({"summary": summary, "recent_positions": recent}, indent=2))
        finally:
            store.close()
        return 0

    if cfg.mode == BotMode.LIVE and cfg.use_simulated_feed:
        print(
            "Error: BOT_MODE=live cannot run with USE_SIMULATED_FEED=true. Pass --live-feed or set USE_SIMULATED_FEED=false.",
            file=sys.stderr,
        )
        return 1

    max_cycles = 1 if args.once else args.cycles
    bot = TradingBot(
        cfg,
        env_path=Path(args.env),
        wait_for_auth=(max_cycles is None),
    )
    try:
        reports = bot.run_forever(max_cycles=max_cycles)
        if reports:
            last = reports[-1]
            print(
                f"Completed {len(reports)} cycle(s) | mode={cfg.mode.value} "
                f"open_positions={last.open_positions} daily_pnl=INR {last.daily_pnl:.2f}"
            )
    finally:
        bot.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
