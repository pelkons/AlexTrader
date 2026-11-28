"""Paper broker that simulates IBKR-style execution on real quotes.

Execution rules (deliberately not optimistic):
- market orders fill at the observed price plus slippage;
- a stop triggers when the observed price is at or below it and fills at the observed price
  minus slippage, so overnight gaps hurt exactly as they would in reality;
- a limit buy fills at the better of the limit and the observed price plus slippage;
- a target (limit sell) fills at the target;
- a trailing stop follows the highest observed price (after its activation level) and never moves down;
- prices are only observed during regular NYSE hours, commission follows IBKR Pro Fixed.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime

from .. import calendar
from ..db import iso, log_event, transaction
from ..marketdata import MarketData
from ..portfolio import EPS, load_account
from .base import BracketRequest

log = logging.getLogger(__name__)

OPEN = ("PENDING", "WORKING")
MAX_QUOTE_AGE_S = 10 * 60


def ibkr_fixed_commission(qty: float, price: float) -> float:
    """IBKR Pro Fixed: $0.005/share, min $1.00, max 1% of trade value."""
    value = qty * price
    return round(min(max(0.005 * qty, 1.0), 0.01 * value), 4)


class SimBroker:
    name = "sim"

    def __init__(self, conn: sqlite3.Connection, data: MarketData, slippage_bps: float = 5.0) -> None:
        self.conn = conn
        self.data = data
        self.slip = slippage_bps / 10_000

    def close(self) -> None:
        pass

    # ---- order entry -------------------------------------------------------------------------

    def _insert(self, now: datetime, **o) -> int:
        cur = self.conn.execute(
            "INSERT INTO orders (ts, symbol, side, qty, type, limit_price, stop_price, role, parent_id, "
            "oca_group, decision_id, status, expires_ts, trail_pct, trail_after) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                iso(now), o["symbol"], o["side"], o["qty"], o["type"], o.get("limit_price"), o.get("stop_price"),
                o["role"], o.get("parent_id"), o.get("oca_group"), o.get("decision_id"), o["status"],
                iso(o["expires"]) if o.get("expires") else None, o.get("trail_pct"), o.get("trail_after"),
            ),
        )
        log_event(self.conn, "order_placed", {"order_id": cur.lastrowid, **{k: v for k, v in o.items() if k != "expires"}}, now)
        return cur.lastrowid

    def submit_bracket(self, req: BracketRequest, now: datetime) -> int:
        if req.qty <= 0:
            raise ValueError("qty must be positive")
        if req.stop <= 0 or (req.limit_price is not None and req.stop >= req.limit_price):
            raise ValueError("stop must be positive and below the limit price")
        oca = uuid.uuid4().hex[:12]
        with transaction(self.conn):
            entry = self._insert(
                now, symbol=req.symbol, side="BUY", qty=req.qty, type=req.entry_type,
                limit_price=req.limit_price, role="ENTRY", decision_id=req.decision_id,
                status="WORKING", expires=req.expires,
            )
            self._insert(
                now, symbol=req.symbol, side="SELL", qty=req.qty, type="STOP", stop_price=req.stop,
                trail_pct=req.trail_pct, trail_after=req.trail_after, role="STOP", parent_id=entry, oca_group=oca, decision_id=req.decision_id, status="PENDING",
            )
            if req.target is not None:
                self._insert(
                    now, symbol=req.symbol, side="SELL", qty=req.qty, type="LIMIT", limit_price=req.target,
                    role="TARGET", parent_id=entry, oca_group=oca, decision_id=req.decision_id, status="PENDING",
                )
        return entry

    def submit_add(self, symbol: str, qty: float, entry_type: str, limit_price: float | None,
                   decision_id: int | None, expires: datetime | None, now: datetime) -> int:
        if qty <= 0:
            raise ValueError("qty must be positive")
        if load_account(self.conn).positions.get(symbol) is None:
            raise ValueError(f"no {symbol} position to add to")
        with transaction(self.conn):
            return self._insert(
                now, symbol=symbol, side="BUY", qty=qty, type=entry_type, limit_price=limit_price,
                role="ENTRY", decision_id=decision_id, status="WORKING", expires=expires,
            )

    def submit_exit(self, symbol: str, qty: float, decision_id: int | None, now: datetime) -> int:
        held = load_account(self.conn).positions.get(symbol)
        if held is None or qty > held.qty + EPS:
            raise ValueError(f"cannot sell {qty} {symbol}: holding {held.qty if held else 0}")
        with transaction(self.conn):
            return self._insert(
                now, symbol=symbol, side="SELL", qty=qty, type="MARKET", role="EXIT",
                decision_id=decision_id, status="WORKING",
            )

    def modify_protection(self, symbol: str, stop: float | None, target: float | None, now: datetime,
                          trail_pct: float | None = None, trail_after: float | None = None) -> None:
        with transaction(self.conn):
            rows = self.conn.execute(
                "SELECT * FROM orders WHERE symbol = ? AND role IN ('STOP','TARGET') AND status IN ('PENDING','WORKING')",
                (symbol,),
            ).fetchall()
            if not rows:
                raise ValueError(f"no protective orders for {symbol}")
            for r in rows:
                if r["role"] == "STOP" and stop is not None:
                    self.conn.execute("UPDATE orders SET stop_price = ? WHERE id = ?", (stop, r["id"]))
                    log_event(self.conn, "order_modified", {"order_id": r["id"], "stop_price": stop}, now)
                if r["role"] == "STOP" and trail_pct is not None:
                    self.conn.execute(
                        "UPDATE orders SET trail_pct = ?, trail_after = ? WHERE id = ?", (trail_pct, trail_after, r["id"])
                    )
                    log_event(self.conn, "order_modified", {"order_id": r["id"], "trail_pct": trail_pct,
                                                            "trail_after": trail_after}, now)
                if r["role"] == "TARGET" and target is not None:
                    self.conn.execute("UPDATE orders SET limit_price = ? WHERE id = ?", (target, r["id"]))
                    log_event(self.conn, "order_modified", {"order_id": r["id"], "limit_price": target}, now)
            if target is not None and not any(r["role"] == "TARGET" for r in rows):
                stop_row = next(r for r in rows if r["role"] == "STOP")
                self._insert(
                    now, symbol=symbol, side="SELL", qty=stop_row["qty"], type="LIMIT", limit_price=target,
                    role="TARGET", parent_id=stop_row["parent_id"], oca_group=stop_row["oca_group"],
                    decision_id=stop_row["decision_id"], status=stop_row["status"],
                )

    def cancel_open_entries(self, now: datetime, reason: str) -> int:
        with transaction(self.conn):
            rows = self.conn.execute(
                "SELECT id FROM orders WHERE role = 'ENTRY' AND status IN ('PENDING','WORKING')"
            ).fetchall()
            for r in rows:
                self._close_order(r["id"], "CANCELLED", reason, now)
        return len(rows)

    # ---- simulation ----------------------------------------------------------------------------

    def _close_order(self, order_id: int, status: str, reason: str, now: datetime) -> None:
        self.conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        log_event(self.conn, f"order_{status.lower()}", {"order_id": order_id, "reason": reason}, now)
        # children of an entry that never filled die with it
        for child in self.conn.execute(
            "SELECT id FROM orders WHERE parent_id = ? AND status = 'PENDING'", (order_id,)
        ).fetchall():
            self.conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (child["id"],))
            log_event(self.conn, "order_cancelled", {"order_id": child["id"], "reason": "parent closed"}, now)

    def _fill(self, order: sqlite3.Row, qty: float, price: float, now: datetime) -> int:
        fee = ibkr_fixed_commission(qty, price)
        if order["side"] == "BUY":
            cash = load_account(self.conn).cash
            if qty * price + fee > cash + 1e-6:
                self._close_order(order["id"], "REJECTED", f"insufficient cash {cash:.2f}", now)
                return 0
        cur = self.conn.execute(
            "INSERT INTO fills (ts, order_id, symbol, side, qty, price, commission) VALUES (?,?,?,?,?,?,?)",
            (iso(now), order["id"], order["symbol"], order["side"], qty, round(price, 4), fee),
        )
        self.conn.execute("UPDATE orders SET status = 'FILLED' WHERE id = ?", (order["id"],))
        log_event(self.conn, "fill", {
            "order_id": order["id"], "role": order["role"], "symbol": order["symbol"], "side": order["side"],
            "qty": qty, "price": round(price, 4), "commission": fee,
        }, now)
        return cur.lastrowid

    def _resize_protection(self, symbol: str, now: datetime) -> None:
        held = load_account(self.conn).positions.get(symbol)
        qty = held.qty if held else 0.0
        for r in self.conn.execute(
            "SELECT id, qty FROM orders WHERE symbol = ? AND role IN ('STOP','TARGET') AND status = 'WORKING'",
            (symbol,),
        ).fetchall():
            if qty <= EPS:
                self.conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (r["id"],))
                log_event(self.conn, "order_cancelled", {"order_id": r["id"], "reason": "position closed"}, now)
            elif abs(r["qty"] - qty) > EPS:
                self.conn.execute("UPDATE orders SET qty = ? WHERE id = ?", (qty, r["id"]))
                log_event(self.conn, "order_modified", {"order_id": r["id"], "qty": qty}, now)

    def _trail(self, o: sqlite3.Row, px: float, now: datetime) -> sqlite3.Row:
        high = max(o["high_water"] or 0.0, px)
        if high != o["high_water"]:
            self.conn.execute("UPDATE orders SET high_water = ? WHERE id = ?", (high, o["id"]))
        if o["trail_after"] is None or high >= o["trail_after"]:
            trailed = round(high * (1 - o["trail_pct"] / 100), 4)
            if trailed > o["stop_price"]:
                self.conn.execute("UPDATE orders SET stop_price = ? WHERE id = ?", (trailed, o["id"]))
                log_event(self.conn, "stop_trailed", {"order_id": o["id"], "symbol": o["symbol"],
                                                       "from": o["stop_price"], "to": trailed, "high": high}, now)
        return self.conn.execute("SELECT * FROM orders WHERE id = ?", (o["id"],)).fetchone()

    def sync(self, now: datetime) -> list[int]:
        """Expire day orders, then match open orders against current quotes."""
        fills: list[int] = []
        with transaction(self.conn):
            for r in self.conn.execute(
                "SELECT id FROM orders WHERE status IN ('PENDING','WORKING') AND expires_ts IS NOT NULL AND expires_ts <= ?",
                (iso(now),),
            ).fetchall():
                self._close_order(r["id"], "EXPIRED", "day order ended", now)

        if not calendar.is_open(now):
            return fills
        open_orders = self.conn.execute(
            "SELECT * FROM orders WHERE status = 'WORKING' ORDER BY id"
        ).fetchall()
        if not open_orders:
            return fills
        quotes = self.data.quotes(sorted({o["symbol"] for o in open_orders}), now)

        with transaction(self.conn):
            # exits first, then protective orders, then entries: never buy with money a sell has not freed yet
            order_rank = {"EXIT": 0, "STOP": 1, "TARGET": 2, "ENTRY": 3}
            for o in sorted(open_orders, key=lambda o: (order_rank[o["role"]], o["id"])):
                o = self.conn.execute("SELECT * FROM orders WHERE id = ?", (o["id"],)).fetchone()
                if o["status"] != "WORKING":
                    continue
                q = quotes.get(o["symbol"])
                if q is None or (now - q.ts).total_seconds() > MAX_QUOTE_AGE_S:
                    continue  # no trade without a fresh print, exactly like a real market
                px = q.price
                if o["role"] == "STOP" and o["trail_pct"]:
                    o = self._trail(o, px, now)
                fill_px = None
                if o["role"] == "ENTRY":
                    if o["type"] == "MARKET":
                        fill_px = px * (1 + self.slip)
                    elif px <= o["limit_price"]:
                        fill_px = min(o["limit_price"], px * (1 + self.slip))
                elif o["role"] == "EXIT":
                    fill_px = px * (1 - self.slip)
                elif o["role"] == "STOP" and px <= o["stop_price"]:
                    fill_px = px * (1 - self.slip)
                elif o["role"] == "TARGET" and px >= o["limit_price"]:
                    fill_px = o["limit_price"]
                if fill_px is None:
                    continue

                qty = o["qty"]
                if o["side"] == "SELL":
                    held = load_account(self.conn).positions.get(o["symbol"])
                    qty = min(qty, held.qty if held else 0.0)
                    if qty <= EPS:
                        self._close_order(o["id"], "CANCELLED", "nothing to sell", now)
                        continue
                fid = self._fill(o, qty, fill_px, now)
                if not fid:
                    continue
                fills.append(fid)
                if o["role"] == "ENTRY":
                    self.conn.execute(
                        "UPDATE orders SET status = 'WORKING' WHERE parent_id = ? AND status = 'PENDING'", (o["id"],)
                    )
                    log_event(self.conn, "protection_active", {"entry_order_id": o["id"]}, now)
                if o["oca_group"] and o["role"] in ("STOP", "TARGET"):
                    for sib in self.conn.execute(
                        "SELECT id FROM orders WHERE oca_group = ? AND id != ? AND status IN ('PENDING','WORKING')",
                        (o["oca_group"], o["id"]),
                    ).fetchall():
                        self.conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (sib["id"],))
                        log_event(self.conn, "order_cancelled", {"order_id": sib["id"], "reason": "OCA sibling filled"}, now)
                self._resize_protection(o["symbol"], now)
        return fills
