"""SQLite WAL persistence for 1m candles, chain snapshots, signals, orders, and positions."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Sequence

from .models import (
    Bar1m,
    ChainMetrics,
    OptionType,
    OrderResult,
    Position,
    TradeSignal,
)


class BotStorage:
    """Thread-safe SQLite WAL store for telemetry, audit logs, and position state."""

    def __init__(self, db_path: str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_wal()
        self._init_schema()

    def _configure_wal(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA foreign_keys=ON;")

    def close(self) -> None:
        self._conn.close()

    def execute_pragma(self, pragma: str) -> Any:
        row = self._conn.execute(f"PRAGMA {pragma};").fetchone()
        return row[0] if row else None

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_risk_state (
                    trade_date TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    peak_realized_pnl REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (trade_date, mode)
                );

                CREATE TABLE IF NOT EXISTS candles_1m (
                    tradingsymbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    instrument_role TEXT NOT NULL,
                    bar_start TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume INTEGER NOT NULL,
                    oi INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (tradingsymbol, exchange, bar_start)
                );

                CREATE TABLE IF NOT EXISTS chain_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    underlying TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    spot_price REAL NOT NULL,
                    futures_price REAL NOT NULL DEFAULT 0.0,
                    atm_strike REAL NOT NULL,
                    pcr_oi REAL NOT NULL,
                    pcr_volume REAL NOT NULL,
                    max_pain_strike REAL NOT NULL,
                    resistance_strike REAL NOT NULL,
                    support_strike REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    underlying TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    tradingsymbol TEXT NOT NULL,
                    strike REAL NOT NULL,
                    option_type TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    target REAL NOT NULL,
                    confidence REAL NOT NULL,
                    reason TEXT NOT NULL,
                    metadata_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    tradingsymbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    average_price REAL NOT NULL,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    underlying TEXT NOT NULL,
                    tradingsymbol TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    strike REAL NOT NULL,
                    option_type TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    lot_size INTEGER NOT NULL,
                    initial_quantity INTEGER NOT NULL DEFAULT 0,
                    partial_profit_booked INTEGER NOT NULL DEFAULT 0,
                    tp2_profit_booked INTEGER NOT NULL DEFAULT 0,
                    partial_realized_pnl REAL NOT NULL DEFAULT 0.0,
                    entry_price REAL NOT NULL,
                    current_price REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    target REAL NOT NULL,
                    highest_price REAL NOT NULL,
                    trailing_active INTEGER NOT NULL,
                    broker_sl_order_id TEXT,
                    manual_override INTEGER NOT NULL DEFAULT 0,
                    opened_at TEXT NOT NULL,
                    entry_order_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    closed_at TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    charges REAL NOT NULL DEFAULT 0.0,
                    mode TEXT NOT NULL
                );
                """
            )
            # Safe schema migration for existing SQLite databases
            existing_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(positions);").fetchall()
            }
            migrations = {
                "initial_quantity": "ALTER TABLE positions ADD COLUMN initial_quantity INTEGER NOT NULL DEFAULT 0;",
                "partial_profit_booked": "ALTER TABLE positions ADD COLUMN partial_profit_booked INTEGER NOT NULL DEFAULT 0;",
                "tp2_profit_booked": "ALTER TABLE positions ADD COLUMN tp2_profit_booked INTEGER NOT NULL DEFAULT 0;",
                "partial_realized_pnl": "ALTER TABLE positions ADD COLUMN partial_realized_pnl REAL NOT NULL DEFAULT 0.0;",
                "manual_override": "ALTER TABLE positions ADD COLUMN manual_override INTEGER NOT NULL DEFAULT 0;",
            }
            for col, ddl in migrations.items():
                if col not in existing_cols:
                    self._conn.execute(ddl)

    def upsert_candles_1m(
        self,
        tradingsymbol: str,
        exchange: str,
        instrument_role: str,
        bars: Sequence[Bar1m],
    ) -> None:
        if not bars:
            return
        rows = [
            (
                tradingsymbol,
                exchange,
                instrument_role,
                b.timestamp.replace(second=0, microsecond=0).isoformat(),
                b.open,
                b.high,
                b.low,
                b.close,
                int(b.volume),
                int(b.oi),
            )
            for b in bars
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO candles_1m (
                    tradingsymbol, exchange, instrument_role, bar_start,
                    open, high, low, close, volume, oi
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def load_candles_1m(
        self, tradingsymbol: str, exchange: str, limit: int = 300
    ) -> List[Bar1m]:
        cur = self._conn.execute(
            """
            SELECT bar_start, open, high, low, close, volume, oi
            FROM candles_1m
            WHERE tradingsymbol = ? AND exchange = ?
            ORDER BY bar_start DESC
            LIMIT ?
            """,
            (tradingsymbol, exchange, limit),
        )
        rows = cur.fetchall()
        out = [
            Bar1m(
                timestamp=datetime.fromisoformat(str(r["bar_start"])),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=int(r["volume"]),
                oi=int(r["oi"]),
            )
            for r in rows
        ]
        out.reverse()
        return out

    def log_chain_metrics(self, metrics: ChainMetrics, ts: datetime) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO chain_snapshots (
                    ts, underlying, expiry, spot_price, futures_price, atm_strike,
                    pcr_oi, pcr_volume, max_pain_strike, resistance_strike, support_strike
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts.isoformat(),
                    metrics.underlying,
                    metrics.expiry.isoformat(),
                    metrics.spot_price,
                    metrics.futures_price,
                    metrics.atm_strike,
                    metrics.pcr_oi,
                    metrics.pcr_volume,
                    metrics.max_pain_strike,
                    metrics.resistance_strike,
                    metrics.support_strike,
                ),
            )

    def log_signal(self, signal: TradeSignal) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO signals (
                    ts, underlying, direction, tradingsymbol, strike,
                    option_type, entry_price, stop_loss, target, confidence, reason, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.timestamp.isoformat(),
                    signal.underlying,
                    signal.direction.value,
                    signal.contract.tradingsymbol,
                    signal.contract.strike,
                    signal.option_type.value,
                    signal.entry_price,
                    signal.stop_loss,
                    signal.target,
                    signal.confidence,
                    signal.reason,
                    json.dumps(signal.metadata),
                ),
            )

    def log_order(self, order: OrderResult, mode: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO orders (
                    order_id, ts, tradingsymbol, side, order_type, quantity,
                    average_price, status, mode, tag, message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order.order_id,
                    order.timestamp.isoformat(),
                    order.tradingsymbol,
                    order.side.value,
                    order.order_type.value,
                    order.quantity,
                    order.average_price,
                    order.status.value,
                    mode,
                    order.tag,
                    order.message,
                ),
            )

    def upsert_position(self, pos: Position, mode: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO positions (
                    position_id, underlying, tradingsymbol, exchange, expiry,
                    strike, option_type, quantity, lot_size,
                    initial_quantity, partial_profit_booked, tp2_profit_booked, partial_realized_pnl,
                    entry_price, current_price, stop_loss, target, highest_price, trailing_active,
                    broker_sl_order_id, manual_override, opened_at, entry_order_id, reason, closed_at,
                    exit_price, exit_reason, realized_pnl, charges, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pos.position_id,
                    pos.underlying,
                    pos.tradingsymbol,
                    pos.exchange,
                    pos.expiry.isoformat(),
                    pos.strike,
                    pos.option_type.value,
                    pos.quantity,
                    pos.lot_size,
                    pos.initial_quantity or pos.quantity,
                    1 if pos.partial_profit_booked else 0,
                    1 if pos.tp2_profit_booked else 0,
                    pos.partial_realized_pnl,
                    pos.entry_price,
                    pos.current_price,
                    pos.stop_loss,
                    pos.target,
                    pos.highest_price,
                    1 if pos.trailing_active else 0,
                    pos.broker_sl_order_id,
                    1 if pos.manual_override else 0,
                    pos.opened_at.isoformat(),
                    pos.entry_order_id,
                    pos.reason,
                    pos.closed_at.isoformat() if pos.closed_at else None,
                    pos.exit_price,
                    pos.exit_reason,
                    pos.realized_pnl,
                    pos.charges,
                    mode,
                ),
            )

    def load_open_positions(self, mode: str) -> List[Position]:
        cur = self._conn.execute(
            "SELECT * FROM positions WHERE closed_at IS NULL AND mode = ? ORDER BY opened_at ASC",
            (mode,),
        )
        return [self._row_to_position(r) for r in cur.fetchall()]

    def upsert_daily_peak_pnl(
        self, target_date: date, mode: str, peak_realized_pnl: float
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO daily_risk_state (trade_date, mode, peak_realized_pnl)
                VALUES (?, ?, ?)
                ON CONFLICT(trade_date, mode) DO UPDATE SET
                    peak_realized_pnl = MAX(daily_risk_state.peak_realized_pnl, excluded.peak_realized_pnl)
                """,
                (target_date.isoformat(), mode, max(0.0, float(peak_realized_pnl))),
            )

    def get_daily_summary(self, target_date: date, mode: str) -> Dict[str, Any]:
        prefix = target_date.isoformat()
        opened_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM positions WHERE opened_at LIKE ? AND mode = ? AND manual_override = 0",
            (f"{prefix}%", mode),
        ).fetchone()
        closed_row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(realized_pnl), 0.0) AS pnl,
                   COALESCE(SUM(charges), 0.0) AS charges
            FROM positions
            WHERE closed_at LIKE ? AND mode = ? AND manual_override = 0
            """,
            (f"{prefix}%", mode),
        ).fetchone()
        open_partial = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(partial_realized_pnl), 0.0) AS partial_pnl,
                   COALESCE(SUM(charges), 0.0) AS open_charges
            FROM positions WHERE closed_at IS NULL AND mode = ? AND manual_override = 0
            """,
            (mode,),
        ).fetchone()
        manual_closed_row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(realized_pnl), 0.0) AS pnl,
                   COALESCE(SUM(charges), 0.0) AS charges
            FROM positions
            WHERE closed_at LIKE ? AND mode = ? AND manual_override = 1
            """,
            (f"{prefix}%", mode),
        ).fetchone()
        manual_open_row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(partial_realized_pnl), 0.0) AS partial_pnl,
                   COALESCE(SUM(charges), 0.0) AS open_charges
            FROM positions WHERE closed_at IS NULL AND mode = ? AND manual_override = 1
            """,
            (mode,),
        ).fetchone()
        peak_row = self._conn.execute(
            "SELECT peak_realized_pnl FROM daily_risk_state WHERE trade_date = ? AND mode = ?",
            (prefix, mode),
        ).fetchone()
        closed_realized = float(closed_row["pnl"])
        total_realized = closed_realized + float(open_partial["partial_pnl"])
        stored_peak = float(peak_row["peak_realized_pnl"]) if peak_row else 0.0
        peak_realized = max(0.0, stored_peak, total_realized)
        return {
            "date": prefix,
            "mode": mode,
            "trades_opened": int(opened_row["cnt"]),
            "trades_closed": int(closed_row["cnt"]),
            "open_positions": int(open_partial["cnt"]),
            "closed_realized_pnl": round(closed_realized, 2),
            "realized_pnl": round(total_realized, 2),
            "peak_realized_pnl": round(peak_realized, 2),
            "total_charges": round(float(closed_row["charges"]) + float(open_partial["open_charges"]), 2),
            "manual_trades_closed": int(manual_closed_row["cnt"]),
            "manual_open_positions": int(manual_open_row["cnt"]),
            "manual_realized_pnl": round(
                float(manual_closed_row["pnl"]) + float(manual_open_row["partial_pnl"]), 2
            ),
            "manual_charges": round(
                float(manual_closed_row["charges"]) + float(manual_open_row["open_charges"]), 2
            ),
        }

    def list_recent_positions(self, limit: int = 20) -> List[Dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC LIMIT ?", (limit,)
        )
        return [dict(r) for r in cur.fetchall()]

    @staticmethod
    def _row_to_position(row: sqlite3.Row) -> Position:
        return Position(
            position_id=str(row["position_id"]),
            underlying=str(row["underlying"]),
            tradingsymbol=str(row["tradingsymbol"]),
            exchange=str(row["exchange"]),
            expiry=date.fromisoformat(str(row["expiry"])),
            strike=float(row["strike"]),
            option_type=OptionType(str(row["option_type"])),
            quantity=int(row["quantity"]),
            lot_size=int(row["lot_size"]),
            initial_quantity=int(row["initial_quantity"]) if row["initial_quantity"] else int(row["quantity"]),
            partial_profit_booked=bool(row["partial_profit_booked"]),
            tp2_profit_booked=bool(row["tp2_profit_booked"]),
            partial_realized_pnl=float(row["partial_realized_pnl"]),
            entry_price=float(row["entry_price"]),
            current_price=float(row["current_price"]),
            stop_loss=float(row["stop_loss"]),
            target=float(row["target"]),
            highest_price=float(row["highest_price"]),
            trailing_active=bool(row["trailing_active"]),
            broker_sl_order_id=str(row["broker_sl_order_id"]) if row["broker_sl_order_id"] else None,
            manual_override=bool(row["manual_override"]) if "manual_override" in row.keys() else False,
            opened_at=datetime.fromisoformat(str(row["opened_at"])),
            entry_order_id=str(row["entry_order_id"]),
            reason=str(row["reason"]),
            closed_at=(
                datetime.fromisoformat(str(row["closed_at"])) if row["closed_at"] else None
            ),
            exit_price=float(row["exit_price"]) if row["exit_price"] is not None else None,
            exit_reason=str(row["exit_reason"] or ""),
            realized_pnl=float(row["realized_pnl"]),
            charges=float(row["charges"]),
        )
