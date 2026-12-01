# Option-Bot — Zerodha Weekly Option Chain Trading Bot

Automated **Option Buying** trading bot for Zerodha Kite Connect v3 supporting configurable Indian index weekly option chains (`NIFTY`, `SENSEX`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`), **Nearest Active Futures** volume confirmation, **1-minute option chart Golden Crossover (`EMA 10/20/50/200`) + `VWAP` + `EMA(9)`**, SQLite WAL persistence, and Paper-to-Live execution.

## Documentation

- [`PRD.md`](PRD.md) — Product requirements, architecture, and entry/exit rules
- [`UserStory.md`](UserStory.md) — Step-by-step Epics, database schemas, and QA acceptance criteria
- [`Additional_Requirements.md`](Additional_Requirements.md) — Oracle Cloud Free Tier hosting, Reserved Static IP setup, `systemd` management, and daily Zerodha login checklist

## Quick Start (Offline Paper Simulation & Backtest)

```bash
cp .env.example .env
python3 main.py --mode paper --simulate --ignore-market-hours --underlyings NIFTY,SENSEX --cycles 3 --interval 0
python3 main.py --status
python3 backtest.py --source simulated --underlying NIFTY --days 15
```

## Run Tests

```bash
PYTHONPATH=src pytest tests -v
```
