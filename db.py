"""Small SQLite decision journal."""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DB_PATH = Path(os.getenv("QP_DB_PATH", Path(__file__).with_name("quant_pilot.sqlite3")))


@contextmanager
def _connection() -> Iterator[sqlite3.Connection]:
    """Commit successful operations and always release the SQLite file handle."""
    connection = sqlite3.connect(DB_PATH)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize() -> None:
    with _connection() as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            instrument TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL,
            trace TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS paper_trades (
            signal_id TEXT PRIMARY KEY, instrument TEXT NOT NULL, bias TEXT NOT NULL,
            quantity REAL NOT NULL, remaining_quantity REAL NOT NULL,
            entry_price REAL NOT NULL, initial_stop_loss REAL NOT NULL,
            stop_loss REAL NOT NULL, take_profit_1 REAL NOT NULL,
            take_profit_2 REAL NOT NULL, entry_time INTEGER NOT NULL,
            last_processed_time INTEGER NOT NULL, opened_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('open', 'closed')),
            realized_pnl REAL NOT NULL DEFAULT 0,
            partial_closed INTEGER NOT NULL DEFAULT 0,
            close_price REAL, close_reason TEXT, closed_at TEXT)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS mt5_orders (
            signal_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
            instrument TEXT NOT NULL, side TEXT NOT NULL, volume REAL NOT NULL,
            request TEXT, ticket INTEGER, fill_price REAL, retcode INTEGER,
            status TEXT NOT NULL, message TEXT NOT NULL)""")


def record(cycle: dict) -> None:
    if hasattr(cycle, "model_dump"):
        cycle = cycle.model_dump(mode="json")
    with _connection() as connection:
        connection.execute(
            "INSERT INTO journal(created_at,instrument,decision,reason,trace) VALUES(?,?,?,?,?)",
            (cycle["timestamp"] if isinstance(cycle["timestamp"], str) else cycle["timestamp"].isoformat(),
             cycle["instrument"], cycle["decision"], cycle["reason"],
             json.dumps([agent.model_dump(mode="json") if hasattr(agent, "model_dump") else agent
                         for agent in cycle["agents"]])))


def recent(limit: int = 50) -> list[dict]:
    with _connection() as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT id,created_at,instrument,decision,reason,trace FROM journal ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(row) for row in rows]


def insert_paper_trade(trade: dict) -> tuple[dict, bool]:
    """Insert one Guardian-approved position; signal IDs are idempotency keys."""
    with _connection() as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """INSERT OR IGNORE INTO paper_trades(
                signal_id,instrument,bias,quantity,remaining_quantity,entry_price,
                initial_stop_loss,stop_loss,take_profit_1,take_profit_2,entry_time,
                last_processed_time,opened_at,status
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'open')""",
            (trade["signal_id"], trade["instrument"], trade["bias"], trade["quantity"],
             trade["quantity"], trade["entry_price"], trade["stop_loss"], trade["stop_loss"],
             trade["take_profit_1"], trade["take_profit_2"], trade["entry_time"],
             trade.get("last_processed_time", trade["entry_time"]), trade["opened_at"]),
        )
        row = connection.execute(
            "SELECT * FROM paper_trades WHERE signal_id=?", (trade["signal_id"],)
        ).fetchone()
    return dict(row), cursor.rowcount == 1


def open_paper_trades() -> list[dict]:
    with _connection() as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT * FROM paper_trades WHERE status='open' ORDER BY opened_at"
        ).fetchall()
    return [dict(row) for row in rows]


def paper_trades(limit: int | None = 100) -> list[dict]:
    with _connection() as connection:
        connection.row_factory = sqlite3.Row
        if limit is None:
            rows = connection.execute(
                "SELECT * FROM paper_trades ORDER BY opened_at DESC"
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM paper_trades ORDER BY opened_at DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(row) for row in rows]


def has_paper_trade(signal_id: str) -> bool:
    with _connection() as connection:
        row = connection.execute(
            "SELECT 1 FROM paper_trades WHERE signal_id=?", (signal_id,)
        ).fetchone()
    return row is not None


def update_paper_trade(trade: dict) -> None:
    with _connection() as connection:
        connection.execute(
            """UPDATE paper_trades SET remaining_quantity=?, stop_loss=?,
                last_processed_time=?, realized_pnl=?, partial_closed=?, status=?,
                close_price=?, close_reason=?, closed_at=? WHERE signal_id=?""",
            (trade["remaining_quantity"], trade["stop_loss"], trade["last_processed_time"],
             trade["realized_pnl"], trade["partial_closed"], trade["status"],
             trade.get("close_price"), trade.get("close_reason"), trade.get("closed_at"),
             trade["signal_id"]),
        )


def get_setting(key: str, default: str = "") -> str:
    with _connection() as connection:
        row = connection.execute(
            "SELECT value FROM app_settings WHERE key=?", (key,)
        ).fetchone()
    return str(row[0]) if row else default


def set_setting(key: str, value: str) -> None:
    with _connection() as connection:
        connection.execute(
            "INSERT INTO app_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def claim_mt5_order(signal_id: str, instrument: str, side: str, volume: float) -> bool:
    """Reserve a signal before sending to prevent duplicate broker orders."""
    with _connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """INSERT OR IGNORE INTO mt5_orders(
                signal_id,created_at,instrument,side,volume,status,message
            ) VALUES(?,?,?,?,?,'pending','Order submission in progress.')""",
            (signal_id, datetime.now(timezone.utc).isoformat(),
             instrument, side, volume),
        )
    return cursor.rowcount == 1


def has_mt5_order(signal_id: str) -> bool:
    with _connection() as connection:
        row = connection.execute(
            "SELECT 1 FROM mt5_orders WHERE signal_id=?", (signal_id,)
        ).fetchone()
    return row is not None


def update_mt5_order(signal_id: str, result: dict) -> None:
    request = result.get("request")
    if request is not None and result.get("managed_target") is not None:
        request = {**request, "managed_target": result["managed_target"]}
    with _connection() as connection:
        connection.execute(
            """UPDATE mt5_orders SET request=?,ticket=?,fill_price=?,retcode=?,
                status=?,message=? WHERE signal_id=?""",
            (
                json.dumps(request) if request is not None else None,
                result.get("ticket"),
                result.get("fill_price"),
                result.get("retcode"),
                result["status"],
                result["message"],
                signal_id,
            ),
        )


def mt5_order_log(limit: int = 50) -> list[dict]:
    with _connection() as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT signal_id,created_at,instrument,side,volume,request,ticket,
                fill_price,retcode,status,message FROM mt5_orders
                ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["request"] = json.loads(item["request"]) if item["request"] else None
        result.append(item)
    return result


def mt5_orders_for_management() -> list[dict]:
    """Return placed orders used to identify positions for management."""
    with _connection() as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT signal_id,created_at,instrument,volume,request,ticket,fill_price,status
               FROM mt5_orders
               WHERE status='placed'
               ORDER BY created_at DESC"""
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["request"] = json.loads(item["request"]) if item["request"] else None
        result.append(item)
    return result
