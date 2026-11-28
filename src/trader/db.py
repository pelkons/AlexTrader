"""SQLite storage. One file is the single source of truth for the whole system.

Tables fall into two groups:
- append-only history (events, limits_history, decisions, fills, cash_flows, equity_snapshots):
  rows are never updated or deleted;
- order book (orders): the status column moves forward, every change is also journaled in events.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DB = Path(os.environ.get("TRADER_DB", Path(__file__).resolve().parents[2] / "var" / "trader.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS limits_history (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    author TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    limits TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode IN ('ACTIVE', 'PAUSED', 'KILLED')),
    reason TEXT NOT NULL,
    ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cash_flows (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    amount REAL NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    run_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    qty REAL NOT NULL CHECK (qty > 0),
    type TEXT NOT NULL CHECK (type IN ('MARKET', 'LIMIT', 'STOP')),
    limit_price REAL,
    stop_price REAL,
    role TEXT NOT NULL CHECK (role IN ('ENTRY', 'STOP', 'TARGET', 'EXIT')),
    parent_id INTEGER REFERENCES orders(id),
    oca_group TEXT,
    decision_id INTEGER REFERENCES decisions(id),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'WORKING', 'FILLED', 'CANCELLED', 'REJECTED', 'EXPIRED')),
    expires_ts TEXT,
    broker_ref TEXT,
    trail_pct REAL,
    trail_after REAL,
    high_water REAL
);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL CHECK (qty > 0),
    price REAL NOT NULL CHECK (price > 0),
    commission REAL NOT NULL CHECK (commission >= 0)
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    session TEXT NOT NULL,
    kind TEXT NOT NULL,
    equity REAL NOT NULL,
    cash REAL NOT NULL,
    positions TEXT NOT NULL,
    benchmarks TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS news_seen (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    key TEXT NOT NULL,
    title TEXT NOT NULL,
    link TEXT NOT NULL,
    source TEXT NOT NULL,
    published TEXT,
    UNIQUE (symbol, key)
);

CREATE TABLE IF NOT EXISTS trade_reviews (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    run_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    opened_ts TEXT NOT NULL,
    closed_ts TEXT NOT NULL,
    pnl REAL NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (symbol, closed_ts)
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_fills_symbol ON fills(symbol);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        raise ValueError("naive datetime")
    return ts.astimezone(timezone.utc).isoformat()


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


MIGRATIONS = {
    "orders": {"trail_pct": "REAL", "trail_after": "REAL", "high_water": "REAL"},
    "fills": {"exec_id": "TEXT"},  # broker execution id: a fill from IBKR is journaled once
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_fills_exec ON fills(exec_id) WHERE exec_id IS NOT NULL")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def log_event(conn: sqlite3.Connection, kind: str, payload: dict[str, Any], ts: datetime | None = None) -> None:
    conn.execute(
        "INSERT INTO events (ts, kind, payload) VALUES (?, ?, ?)",
        (iso(ts or utcnow()), kind, json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)),
    )
