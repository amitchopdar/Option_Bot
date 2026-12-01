"""CLI backtest runner for Option-Bot."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from zerodha_bot.backtester import (
    export_trades_csv,
    run_csv_pair_backtest,
    run_simulated_backtest,
    run_sqlite_candles_summary,
)
from zerodha_bot.config import load_config
from zerodha_bot.models import OptionType


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Option-Bot Backtester")
    parser.add_argument("--env", default=str(PROJECT_ROOT / ".env"))
    parser.add_argument(
        "--source",
        choices=["simulated", "csv", "sqlite-info"],
        default="simulated",
        help="Backtest data source",
    )
    parser.add_argument("--underlying", default="NIFTY")
    parser.add_argument("--days", type=int, default=15)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--futures-csv", default=None)
    parser.add_argument("--option-csv", default=None)
    parser.add_argument("--option-type", choices=["CE", "PE"], default="CE")
    parser.add_argument("--export-csv", default=None, help="Optional path to export backtest trades CSV")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    cfg = load_config(Path(args.env))

    if args.source == "sqlite-info":
        counts = run_sqlite_candles_summary(cfg.db_path)
        print(json.dumps({"db_path": cfg.db_path, "recorded_candles_1m": counts}, indent=2))
        return 0

    if args.source == "csv":
        if not args.futures_csv or not args.option_csv:
            print("Error: --futures-csv and --option-csv are required for --source csv", file=sys.stderr)
            return 1
        report = run_csv_pair_backtest(
            cfg,
            args.underlying,
            Path(args.futures_csv),
            Path(args.option_csv),
            option_type=OptionType(args.option_type),
        )
    else:
        report = run_simulated_backtest(
            cfg,
            underlying=args.underlying,
            days=args.days,
            seed=args.seed,
        )

    if args.export_csv:
        export_trades_csv(report, Path(args.export_csv))

    summary = {k: v for k, v in asdict(report).items() if k != "trades"}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
