"""Account state derived purely from the journal (cash_flows + fills). Nothing here is stored twice."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field


@dataclass
class Position:
    symbol: str
    qty: float = 0.0
    avg_cost: float = 0.0  # includes buy commissions
    realized: float = 0.0  # net of all commissions
    opened_ts: str | None = None


@dataclass
class Account:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    deposits: float = 0.0
    realized: float = 0.0  # all closed P/L, net of commissions

    def market_value(self, prices: dict[str, float]) -> float:
        return sum(p.qty * prices[s] for s, p in self.positions.items())

    def equity(self, prices: dict[str, float]) -> float:
        return self.cash + self.market_value(prices)


EPS = 1e-9


def load_account(conn: sqlite3.Connection) -> Account:
    deposits = conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM cash_flows").fetchone()["s"]
    cash = float(deposits)
    positions: dict[str, Position] = {}
    for f in conn.execute("SELECT * FROM fills ORDER BY id"):
        pos = positions.setdefault(f["symbol"], Position(f["symbol"]))
        qty, price, fee = f["qty"], f["price"], f["commission"]
        if f["side"] == "BUY":
            cost = qty * price + fee
            if pos.qty <= EPS:
                pos.opened_ts = f["ts"]
            pos.avg_cost = (pos.avg_cost * pos.qty + cost) / (pos.qty + qty)
            pos.qty += qty
            cash -= cost
        else:
            if qty > pos.qty + EPS:
                raise RuntimeError(f"journal sells more {f['symbol']} than held (fill {f['id']})")
            proceeds = qty * price - fee
            pos.realized += proceeds - qty * pos.avg_cost
            pos.qty -= qty
            cash += proceeds
            if pos.qty <= EPS:
                pos.qty, pos.avg_cost, pos.opened_ts = 0.0, 0.0, None
    held = {s: p for s, p in positions.items() if p.qty > EPS}
    realized = sum(p.realized for p in positions.values())
    return Account(cash=cash, positions=held, deposits=float(deposits), realized=realized)



@dataclass
class ClosedTrade:
    symbol: str
    opened_ts: str
    closed_ts: str
    bought_qty: float
    cost: float  # all buys incl. commissions
    proceeds: float  # all sells net of commissions
    exit_roles: list[str]

    @property
    def pnl(self) -> float:
        return self.proceeds - self.cost

    @property
    def pnl_pct(self) -> float:
        return self.pnl / self.cost * 100 if self.cost else 0.0


def closed_trades(conn: sqlite3.Connection) -> list[ClosedTrade]:
    """Round trips: from the first buy of a flat symbol until it is flat again."""
    open_: dict[str, dict] = {}
    done: list[ClosedTrade] = []
    rows = conn.execute(
        "SELECT f.*, o.role FROM fills f JOIN orders o ON o.id = f.order_id ORDER BY f.id"
    ).fetchall()
    for f in rows:
        t = open_.setdefault(f["symbol"], {"opened": f["ts"], "qty": 0.0, "bought": 0.0, "cost": 0.0,
                                           "proceeds": 0.0, "roles": []})
        if f["side"] == "BUY":
            t["qty"] += f["qty"]
            t["bought"] += f["qty"]
            t["cost"] += f["qty"] * f["price"] + f["commission"]
        else:
            t["qty"] -= f["qty"]
            t["proceeds"] += f["qty"] * f["price"] - f["commission"]
            t["roles"].append(f["role"])
            if t["qty"] <= EPS:
                done.append(ClosedTrade(f["symbol"], t["opened"], f["ts"], t["bought"], t["cost"], t["proceeds"], t["roles"]))
                del open_[f["symbol"]]
    return done
