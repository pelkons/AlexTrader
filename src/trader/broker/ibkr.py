"""Interactive Brokers behind the same interface as the simulator. Paper account now, live later.

The local journal stays the single source of truth. Every order is first written to `orders`, then
sent to IBKR tagged with orderRef "trader:<local id>". Fills come back from IBKR executions and are
written to `fills` exactly once (keyed by execId), with IBKR's real price and commission.

After every sync the journal is reconciled with the account:
- a position that differs from the journal pauses the system (no new buys) until a human looks;
- a cash difference is recorded as an event.

Kept local, exactly as in the simulator:
- trailing stops: the guardian follows the high from quotes and moves the stop at IBKR up;
- protective orders follow the position size after every fill (ADD grows them, a partial exit shrinks them);
- a held position always has a working stop: if one disappears it is placed again at the last level.

IBKR does not accept fractional quantities through the API (error 10243), so with this broker
the allow_fractional limit must be off; a fractional order is rejected here before it is sent.

Only one process talks to the gateway at a time (file lock), always with the same API client id,
so orders placed by the minute tick can be modified or cancelled from the website's kill button.
"""

from __future__ import annotations

import fcntl
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from .. import calendar
from ..db import iso, log_event, transaction
from ..limits import current_mode, set_mode
from ..marketdata import MarketData
from ..portfolio import EPS, load_account
from .base import BracketRequest
from .sim import MAX_QUOTE_AGE_S, OPEN, SimBroker, ibkr_fixed_commission

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
REF = "trader:"
QTY_TOL = 1e-4
CASH_TOL = 5.0
MAX_LIMIT_ABOVE_MARKET = 0.02  # IBKR cancels a buy limit ~3% above the market; send at most 2% above
UNREACHABLE_EVERY = timedelta(minutes=15)
REQUEST_TIMEOUT_S = 20                       # no single request to the gateway may hang the minute tick
GATEWAY_STALE = timedelta(minutes=10)        # no successful sync this long → restart the gateway container
RESTART_EVERY = timedelta(minutes=20)
MISMATCH_REASON = "расхождение позиций со счётом IBKR: "
MISMATCH_GRACE = timedelta(minutes=3)  # a gateway that just (re)connected may briefly report no positions
IB_OPEN = {"ApiPending", "PendingSubmit", "PreSubmitted", "Submitted", "PendingCancel"}
IB_CANCELLED = {"Cancelled", "ApiCancelled"}


class BrokerUnavailable(RuntimeError):
    pass


class BrokerRejected(RuntimeError):
    pass


@dataclass(frozen=True)
class OrderSpec:
    local_id: int
    symbol: str
    side: str
    qty: float
    type: str  # MARKET / LIMIT / STOP
    limit_price: float | None
    stop_price: float | None
    tif: str  # DAY / GTC
    parent_local_id: int | None
    oca_group: str | None


@dataclass(frozen=True)
class BrokerOrder:
    local_id: int
    status: str  # IBKR status string
    filled: float
    why: str = ""


@dataclass(frozen=True)
class Execution:
    exec_id: str
    local_id: int
    symbol: str
    side: str  # BUY / SELL
    qty: float
    price: float
    commission: float | None  # None until IBKR has sent the commission report
    ts: datetime


class Gateway(Protocol):
    account: str

    def place(self, specs: list[OrderSpec]) -> dict[int, str]: ...
    def modify(self, local_id: int, qty: float | None = None, limit_price: float | None = None,
               stop_price: float | None = None) -> None: ...
    def cancel(self, local_id: int) -> None: ...
    def orders(self) -> dict[int, BrokerOrder]: ...
    def executions(self) -> list[Execution]: ...
    def positions(self) -> dict[str, float]: ...
    def cash(self) -> float | None: ...
    def close(self) -> None: ...


def _local_id(order_ref: str | None) -> int | None:
    if order_ref and order_ref.startswith(REF):
        try:
            return int(order_ref[len(REF):])
        except ValueError:
            return None
    return None


class IbGateway:
    """The real connection, through ib_async to the IB Gateway container."""

    IB_TYPE = {"MARKET": "MKT", "LIMIT": "LMT", "STOP": "STP"}

    def __init__(self, host: str, port: int, client_id: int, timeout: float = 15) -> None:
        from ib_async import IB

        self.ib = IB()
        try:
            self.ib.connect(host, port, clientId=client_id, timeout=timeout)
        except Exception as exc:
            raise BrokerUnavailable(f"IB Gateway {host}:{port} недоступен: {exc!r}") from exc
        self.ib.RequestTimeout = REQUEST_TIMEOUT_S
        self._why: dict[int, str] = {}
        self.ib.errorEvent += self._on_error
        self.account = self.ib.managedAccounts()[0]
        self._completed_loaded = False

    def _on_error(self, req_id, code, msg, *_args) -> None:
        if req_id and req_id > 0 and code not in (399,):  # 399 is an informational warning
            self._why[req_id] = f"{code}: {msg}".replace("<br>", "")

    def _reason(self, t) -> str:
        return self._why.get(t.order.orderId) or (t.log[-1].message if t.log else "")

    def _contract(self, symbol: str):
        from ib_async import Stock

        contract = Stock(symbol, "SMART", "USD")
        if not self.ib.qualifyContracts(contract):
            raise BrokerRejected(f"IBKR не знает инструмент {symbol}")
        return contract

    def _trade(self, local_id: int):
        found = [t for t in self.ib.trades() if t.order.orderRef == f"{REF}{local_id}"]
        if not found:
            raise BrokerRejected(f"ордер {local_id} не найден у IBKR")
        return found[-1]

    def _check(self, trades: list, wait: float = 2.0) -> None:
        self.ib.sleep(wait)
        bad = [t for t in trades if t.orderStatus.status in ("Inactive", *IB_CANCELLED)]
        if bad:
            msgs = "; ".join(f"{t.order.orderRef}: {t.orderStatus.status} {self._reason(t)}" for t in bad)
            raise BrokerRejected(msgs)

    def place(self, specs: list[OrderSpec]) -> dict[int, str]:
        from ib_async import Order

        contract = self._contract(specs[0].symbol)
        ids: dict[int, int] = {}
        trades = []
        for i, s in enumerate(specs):
            o = Order(
                action=s.side, totalQuantity=s.qty, orderType=self.IB_TYPE[s.type], tif=s.tif,
                orderRef=f"{REF}{s.local_id}", account=self.account, outsideRth=False,
                transmit=i == len(specs) - 1,  # a bracket goes out as one unit with its last order
            )
            o.orderId = self.ib.client.getReqId()
            if s.limit_price is not None:
                o.lmtPrice = s.limit_price
            if s.stop_price is not None:
                o.auxPrice = s.stop_price
            if s.parent_local_id is not None:
                o.parentId = ids.get(s.parent_local_id) or self._trade(s.parent_local_id).order.orderId
            if s.oca_group:
                o.ocaGroup, o.ocaType = f"trader-{s.oca_group}", 2  # one fills → the other shrinks, overfill-protected
            trades.append(self.ib.placeOrder(contract, o))
            ids[s.local_id] = o.orderId
        self._check(trades)
        return {k: str(v) for k, v in ids.items()}

    def modify(self, local_id: int, qty: float | None = None, limit_price: float | None = None,
               stop_price: float | None = None) -> None:
        t = self._trade(local_id)
        o = t.order
        if qty is not None:
            o.totalQuantity = qty
        if limit_price is not None:
            o.lmtPrice = limit_price
        if stop_price is not None:
            o.auxPrice = stop_price
        o.transmit = True
        self._check([self.ib.placeOrder(t.contract, o)], wait=1.0)

    def cancel(self, local_id: int) -> None:
        t = self._trade(local_id)
        if t.orderStatus.status in IB_OPEN:
            self.ib.cancelOrder(t.order)
            self.ib.sleep(1.0)

    def orders(self) -> dict[int, BrokerOrder]:
        if not self._completed_loaded:
            try:
                self.ib.reqCompletedOrders(apiOnly=True)
            except TimeoutError as exc:  # seen after an IBKR connectivity loss: the gateway is half alive
                raise BrokerUnavailable("шлюз не отвечает на запрос завершённых ордеров") from exc
            self._completed_loaded = True
        out: dict[int, BrokerOrder] = {}
        for t in self.ib.trades():
            lid = _local_id(t.order.orderRef)
            if lid is None:
                continue
            why = next((e.message for e in reversed(t.log) if e.errorCode), "")
            out[lid] = BrokerOrder(lid, t.orderStatus.status, float(t.orderStatus.filled or 0), why)
        return out

    def executions(self) -> list[Execution]:
        out = []
        for f in self.ib.reqExecutions():
            lid = _local_id(f.execution.orderRef)
            if lid is None:
                continue
            cr = f.commissionReport
            commission = float(cr.commission) if cr and cr.execId else None
            out.append(Execution(
                exec_id=f.execution.execId, local_id=lid, symbol=f.contract.symbol,
                side="BUY" if f.execution.side == "BOT" else "SELL", qty=float(f.execution.shares),
                price=float(f.execution.price), commission=commission, ts=f.time.astimezone(timezone.utc),
            ))
        return out

    def positions(self) -> dict[str, float]:
        return {p.contract.symbol: float(p.position) for p in self.ib.positions(self.account) if float(p.position)}

    def cash(self) -> float | None:
        for v in self.ib.accountValues(self.account):
            if v.tag == "TotalCashValue" and v.currency in ("USD", "BASE"):
                return float(v.value)
        return None

    def close(self) -> None:
        self.ib.disconnect()


def check_paper(gw: Gateway, cfg: dict) -> None:
    """Paper accounts at IBKR start with D (DU…). Refuse to trade a live account by mistake."""
    if cfg["broker"] == "ibkr-paper" and not gw.account.startswith("D"):
        gw.close()
        raise BrokerUnavailable(f"счёт {gw.account} не похож на бумажный (ожидается DU…); торговля остановлена")


class GatewayLock:
    """One process at a time talks to the gateway (the tick and the site's kill button share a client id)."""

    def __init__(self, path: Path, wait_s: float = 90) -> None:
        self.path, self.wait_s, self._fh = path, wait_s, None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "w")
        deadline = time.monotonic() + self.wait_s
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fh = fh
                return
            except BlockingIOError:
                if time.monotonic() > deadline:
                    fh.close()
                    raise BrokerUnavailable("шлюз занят другим процессом")
                time.sleep(0.5)

    def release(self) -> None:
        if self._fh:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None


class IBKRBroker(SimBroker):
    """Same journal and validation as the simulator; IBKR does the matching."""

    def __init__(self, conn: sqlite3.Connection, data: MarketData, connect: Callable[[], Gateway],
                 lock: GatewayLock | None = None, name: str = "ibkr-paper",
                 health: Path | None = None, restart: Callable[[], None] | None = None) -> None:
        super().__init__(conn, data, slippage_bps=0.0)
        self.name = name
        self._connect = connect
        self._lock = lock
        self._health = health    # touched after every fully successful sync
        self._restart = restart  # restarts the gateway container
        self._gw: Gateway | None = None
        self.last_reconcile: dict | None = None

    # ---- connection --------------------------------------------------------------------------

    def gateway(self) -> Gateway:
        if self._gw is None:
            if self._lock:
                self._lock.acquire()
            try:
                self._gw = self._connect()
            except Exception:
                if self._lock:
                    self._lock.release()
                raise
        return self._gw

    def close(self) -> None:
        if self._gw is not None:
            try:
                self._gw.close()
            finally:
                self._gw = None
                if self._lock:
                    self._lock.release()

    def _broker_error(self, ids: list[int], exc: Exception, now: datetime) -> None:
        with transaction(self.conn):
            for oid in ids:
                status = self.conn.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()["status"]
                if status in OPEN:
                    self._close_order(oid, "REJECTED", f"IBKR: {exc}", now)
            log_event(self.conn, "broker_error", {"orders": ids, "error": str(exc)}, now)

    def _spec(self, row: sqlite3.Row) -> OrderSpec:
        return OrderSpec(
            local_id=row["id"], symbol=row["symbol"], side=row["side"], qty=row["qty"], type=row["type"],
            limit_price=row["limit_price"], stop_price=row["stop_price"],
            tif="DAY" if row["role"] in ("ENTRY", "EXIT") else "GTC",
            parent_local_id=row["parent_id"] if row["status"] == "PENDING" else None,
            oca_group=row["oca_group"],
        )

    def _transmit(self, ids: list[int], now: datetime) -> None:
        rows = [self.conn.execute("SELECT * FROM orders WHERE id = ?", (i,)).fetchone() for i in ids]
        if any(abs(r["qty"] - round(r["qty"])) > QTY_TOL for r in rows):
            self._broker_error(ids, BrokerRejected("IBKR API не принимает дробные акции (ошибка 10243); "
                                                   "лимит allow_fractional должен быть выключен"), now)
            return
        try:
            refs = self.gateway().place([self._spec(r) for r in rows])
        except Exception as exc:
            log.warning("IBKR rejected orders %s: %r", ids, exc)
            for oid in ids:  # never leave half a bracket live at the broker (an entry without its stop)
                try:
                    self.gateway().cancel(oid)
                except Exception:
                    pass
            self._broker_error(ids, exc, now)
            return
        with transaction(self.conn):
            for oid, ref in refs.items():
                self.conn.execute("UPDATE orders SET broker_ref = ? WHERE id = ?", (ref, oid))
            log_event(self.conn, "broker_sent", {"orders": ids, "refs": refs}, now)

    def _push(self, oid: int, now: datetime, **changes) -> None:
        try:
            if changes.pop("cancel", False):
                self.gateway().cancel(oid)
            else:
                self.gateway().modify(oid, **changes)
        except Exception as exc:
            log.warning("IBKR change of order %s failed: %r", oid, exc)
            with transaction(self.conn):
                log_event(self.conn, "broker_error", {"orders": [oid], "change": changes, "error": str(exc)}, now)

    # ---- order entry -------------------------------------------------------------------------

    def _market_limit(self, symbol: str, limit: float | None, now: datetime) -> float | None:
        """A buy limit far above the market is cancelled by IBKR; cap it near the market (it only gets cheaper)."""
        if limit is None:
            return None
        q = self.data.quotes([symbol], now).get(symbol)
        if q is None:
            return limit
        cap = round(q.price * (1 + MAX_LIMIT_ABOVE_MARKET), 2)
        if limit > cap:
            with transaction(self.conn):
                log_event(self.conn, "limit_capped", {"symbol": symbol, "limit": limit, "sent": cap,
                                                      "market": q.price}, now)
            return cap
        return limit

    def submit_bracket(self, req: BracketRequest, now: datetime) -> int:
        if req.entry_type == "LIMIT":
            capped = self._market_limit(req.symbol, req.limit_price, now)
            if capped != req.limit_price and req.stop < capped:
                from dataclasses import replace
                req = replace(req, limit_price=capped)
        entry = super().submit_bracket(req, now)
        children = [r["id"] for r in self.conn.execute("SELECT id FROM orders WHERE parent_id = ? ORDER BY id", (entry,))]
        self._transmit([entry, *children], now)
        return entry

    def submit_add(self, symbol: str, qty: float, entry_type: str, limit_price: float | None,
                   decision_id: int | None, expires: datetime | None, now: datetime) -> int:
        if entry_type == "LIMIT":
            limit_price = self._market_limit(symbol, limit_price, now)
        oid = super().submit_add(symbol, qty, entry_type, limit_price, decision_id, expires, now)
        self._transmit([oid], now)
        return oid

    def submit_exit(self, symbol: str, qty: float, decision_id: int | None, now: datetime) -> int:
        held = load_account(self.conn).positions.get(symbol)
        if held is None or qty > held.qty + EPS:
            raise ValueError(f"cannot sell {qty} {symbol}: holding {held.qty if held else 0}")
        # protection must never sell what the exit already sells: shrink it first, or cancel on a full exit
        remaining = held.qty - qty
        for r in self._protective(symbol):
            if remaining <= EPS:
                self._push(r["id"], now, cancel=True)
                with transaction(self.conn):
                    self.conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (r["id"],))
                    log_event(self.conn, "order_cancelled", {"order_id": r["id"], "reason": "exit"}, now)
            else:
                self._set_qty(r, remaining, now)
        oid = super().submit_exit(symbol, qty, decision_id, now)
        self._transmit([oid], now)
        return oid

    def modify_protection(self, symbol: str, stop: float | None, target: float | None, now: datetime,
                          trail_pct: float | None = None, trail_after: float | None = None) -> None:
        before = {r["id"] for r in self._protective(symbol, include_pending=True)}
        super().modify_protection(symbol, stop, target, now, trail_pct=trail_pct, trail_after=trail_after)
        for r in self._protective(symbol, include_pending=True):
            if r["id"] not in before:
                self._transmit([r["id"]], now)
            elif r["role"] == "STOP" and stop is not None:
                self._push(r["id"], now, stop_price=r["stop_price"])
            elif r["role"] == "TARGET" and target is not None:
                self._push(r["id"], now, limit_price=r["limit_price"])

    def cancel_open_entries(self, now: datetime, reason: str) -> int:
        rows = self.conn.execute("SELECT id FROM orders WHERE role = 'ENTRY' AND status IN ('PENDING','WORKING')").fetchall()
        for r in rows:
            self._push(r["id"], now, cancel=True)  # IBKR cancels the bracket children with the parent
        return super().cancel_open_entries(now, reason)

    # ---- sync --------------------------------------------------------------------------------

    def _protective(self, symbol: str, include_pending: bool = False) -> list[sqlite3.Row]:
        statuses = "('PENDING','WORKING')" if include_pending else "('WORKING')"
        return self.conn.execute(
            f"SELECT * FROM orders WHERE symbol = ? AND role IN ('STOP','TARGET') AND status IN {statuses} ORDER BY id",
            (symbol,),
        ).fetchall()

    def _set_qty(self, r: sqlite3.Row, qty: float, now: datetime) -> None:
        self._push(r["id"], now, qty=qty)
        with transaction(self.conn):
            self.conn.execute("UPDATE orders SET qty = ? WHERE id = ?", (qty, r["id"]))
            log_event(self.conn, "order_modified", {"order_id": r["id"], "qty": qty}, now)

    def _follow_position(self, symbol: str, now: datetime) -> None:
        """Protective orders always cover exactly the held quantity."""
        held = load_account(self.conn).positions.get(symbol)
        qty = held.qty if held else 0.0
        for r in self._protective(symbol):
            if qty <= EPS:
                self._push(r["id"], now, cancel=True)
                with transaction(self.conn):
                    self.conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (r["id"],))
                    log_event(self.conn, "order_cancelled", {"order_id": r["id"], "reason": "position closed"}, now)
            elif abs(r["qty"] - qty) > EPS:
                self._set_qty(r, qty, now)

    def _record_fills(self, gw: Gateway, now: datetime) -> tuple[list[int], set[str]]:
        fills: list[int] = []
        touched: set[str] = set()
        for e in sorted(gw.executions(), key=lambda e: e.ts):
            order = self.conn.execute("SELECT * FROM orders WHERE id = ?", (e.local_id,)).fetchone()
            if order is None or self.conn.execute("SELECT 1 FROM fills WHERE exec_id = ?", (e.exec_id,)).fetchone():
                continue
            commission = e.commission
            if commission is None:  # a fresh connection often has no commission report: estimate, never wait
                commission = ibkr_fixed_commission(e.qty, e.price)
            with transaction(self.conn):
                cur = self.conn.execute(
                    "INSERT INTO fills (ts, order_id, symbol, side, qty, price, commission, exec_id) VALUES (?,?,?,?,?,?,?,?)",
                    (iso(e.ts), e.local_id, e.symbol, e.side, e.qty, round(e.price, 4), round(commission, 4), e.exec_id),
                )
                log_event(self.conn, "fill", {
                    "order_id": e.local_id, "role": order["role"], "symbol": e.symbol, "side": e.side, "qty": e.qty,
                    "price": round(e.price, 4), "commission": commission, "exec_id": e.exec_id,
                    "commission_estimated": e.commission is None,
                }, now)
            fills.append(cur.lastrowid)
            touched.add(e.symbol)
        return fills, touched

    def _update_statuses(self, gw: Gateway, now: datetime) -> set[str]:
        touched: set[str] = set()
        theirs = gw.orders()
        for o in self.conn.execute("SELECT * FROM orders WHERE broker_ref IS NOT NULL AND status IN ('PENDING','WORKING')").fetchall():
            b = theirs.get(o["id"])
            if b is None or b.status in IB_OPEN:
                continue
            filled = self.conn.execute("SELECT COALESCE(SUM(qty), 0) AS q FROM fills WHERE order_id = ?", (o["id"],)).fetchone()["q"]
            if b.status == "Filled":
                if filled + QTY_TOL < max(b.filled, o["qty"]):
                    continue  # wait until every execution is in the journal (children stay PENDING meanwhile)
                status, reason = "FILLED", "filled at IBKR"
            elif b.status in IB_CANCELLED:
                expired = o["expires_ts"] and o["expires_ts"] <= iso(now)
                status, reason = ("EXPIRED", "day order ended") if expired else ("CANCELLED", b.why or "cancelled at IBKR")
            else:  # Inactive: IBKR refused it
                status, reason = "REJECTED", b.why or b.status
            with transaction(self.conn):
                self.conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, o["id"]))
                log_event(self.conn, f"order_{status.lower()}", {"order_id": o["id"], "reason": reason}, now)
                if o["role"] == "ENTRY":
                    kids = self.conn.execute(
                        "SELECT id FROM orders WHERE parent_id = ? AND status = 'PENDING'", (o["id"],)
                    ).fetchall()
                    new = "WORKING" if filled > EPS else "CANCELLED"
                    for k in kids:
                        self.conn.execute("UPDATE orders SET status = ? WHERE id = ?", (new, k["id"]))
                    if kids and new == "WORKING":
                        log_event(self.conn, "protection_active", {"entry_order_id": o["id"]}, now)
            touched.add(o["symbol"])
        return touched

    def _cancel_orphans(self, gw: Gateway, now: datetime) -> None:
        """An order the journal considers closed must not stay live at IBKR (e.g. a duplicate stop)."""
        for lid, b in gw.orders().items():
            if b.status not in IB_OPEN or b.status == "PendingCancel":
                continue
            row = self.conn.execute("SELECT status FROM orders WHERE id = ?", (lid,)).fetchone()
            if row is None or row["status"] in OPEN:
                continue
            self._push(lid, now, cancel=True)
            with transaction(self.conn):
                log_event(self.conn, "orphan_cancelled", {"order_id": lid, "journal_status": row["status"],
                                                          "ibkr_status": b.status}, now)

    def _trail_stops(self, now: datetime) -> None:
        if not calendar.is_open(now):
            return
        stops = self.conn.execute("SELECT * FROM orders WHERE role = 'STOP' AND status = 'WORKING' AND trail_pct IS NOT NULL").fetchall()
        if not stops:
            return
        quotes = self.data.quotes(sorted({s["symbol"] for s in stops}), now)
        for s in stops:
            q = quotes.get(s["symbol"])
            if q is None or (now - q.ts).total_seconds() > MAX_QUOTE_AGE_S:
                continue
            with transaction(self.conn):
                new = self._trail(s, q.price, now)
            if new["stop_price"] > s["stop_price"]:
                self._push(s["id"], now, stop_price=new["stop_price"])

    def _ensure_stops(self, now: datetime) -> None:
        """A held position without a working stop (and not being sold) gets its last stop back."""
        for sym, pos in load_account(self.conn).positions.items():
            covered = self.conn.execute(
                "SELECT 1 FROM orders WHERE symbol = ? AND ((role = 'STOP' AND status = 'WORKING') OR "
                "(role IN ('EXIT','ENTRY') AND status IN ('PENDING','WORKING'))) LIMIT 1", (sym,),
            ).fetchone()
            if covered:
                continue
            last = self.conn.execute(
                "SELECT * FROM orders WHERE symbol = ? AND role = 'STOP' ORDER BY id DESC LIMIT 1", (sym,)
            ).fetchone()
            if last is None:
                with transaction(self.conn):
                    log_event(self.conn, "unprotected_position", {"symbol": sym}, now)
                continue
            with transaction(self.conn):
                oid = self._insert(
                    now, symbol=sym, side="SELL", qty=pos.qty, type="STOP", stop_price=last["stop_price"],
                    trail_pct=last["trail_pct"], trail_after=last["trail_after"], role="STOP",
                    parent_id=last["parent_id"], oca_group=None, decision_id=last["decision_id"], status="WORKING",
                )
                log_event(self.conn, "protection_restored", {"symbol": sym, "order_id": oid, "stop": last["stop_price"]}, now)
            self._transmit([oid], now)

    def reconcile(self, gw: Gateway, now: datetime) -> dict:
        acct = load_account(self.conn)
        theirs = gw.positions()
        ours = {s: p.qty for s, p in acct.positions.items()}
        diffs = {s: {"journal": ours.get(s, 0.0), "ibkr": theirs.get(s, 0.0)}
                 for s in set(ours) | set(theirs) if abs(ours.get(s, 0.0) - theirs.get(s, 0.0)) > QTY_TOL}
        cash = gw.cash()
        out: dict = {"account": gw.account, "positions_ok": not diffs, "cash_journal": round(acct.cash, 2),
                     "cash_ibkr": cash}
        if diffs:
            out["position_diffs"] = diffs
        if cash is not None and abs(cash - acct.cash) > CASH_TOL:
            out["cash_diff"] = round(cash - acct.cash, 2)
        last = self.conn.execute(
            "SELECT id, ts, payload FROM events WHERE kind = 'reconcile' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if diffs and last is not None:
            seen = json.loads(last["payload"]).get("position_diffs")
            persisted = seen == json.loads(json.dumps(diffs)) and datetime.fromisoformat(last["ts"]) <= now - MISMATCH_GRACE
            mode, _ = current_mode(self.conn)
            if persisted and mode == "ACTIVE":
                set_mode(self.conn, "PAUSED", MISMATCH_REASON +
                         ", ".join(f"{s} журнал {d['journal']:g} / IBKR {d['ibkr']:g}" for s, d in sorted(diffs.items())), now)
        elif not diffs and cash is not None and last is not None:
            # lift only the pause this check set itself, once the match has lasted as long as a mismatch must
            steady = (json.loads(last["payload"]).get("positions_ok")
                      and datetime.fromisoformat(last["ts"]) <= now - MISMATCH_GRACE)
            mode, reason = current_mode(self.conn)
            if steady and mode == "PAUSED" and reason.startswith(MISMATCH_REASON):
                set_mode(self.conn, "ACTIVE", "позиции снова совпадают с IBKR", now)
        problem = self.conn.execute(
            "SELECT MAX(id) AS id FROM events WHERE kind IN ('broker_unreachable','broker_error')"
        ).fetchone()["id"]
        summary = {k: out.get(k) for k in ("positions_ok", "position_diffs", "cash_diff")}
        if (last is None or (problem or 0) > last["id"]
                or {k: json.loads(last["payload"]).get(k) for k in summary} != summary):
            with transaction(self.conn):
                log_event(self.conn, "reconcile", out, now)  # journaled when the picture changes or after a problem
        return out

    def _last_ok(self) -> datetime | None:
        if self._health and self._health.exists():
            return datetime.fromtimestamp(self._health.stat().st_mtime, timezone.utc)
        return None

    def _broker_down(self, exc: Exception, now: datetime) -> None:
        """Never let a sick gateway stop the tick: journal it, and restart the gateway if it stays sick."""
        log.warning("IBKR sync failed: %r", exc)
        last = self.conn.execute(
            "SELECT ts FROM events WHERE kind = 'broker_unreachable' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if last is None or datetime.fromisoformat(last["ts"]) <= now - UNREACHABLE_EVERY:
            with transaction(self.conn):
                log_event(self.conn, "broker_unreachable", {"error": str(exc) or repr(exc)}, now)
        if self._restart is None:
            return
        ok = self._last_ok()
        ny = now.astimezone(NY)
        nightly = (ny.hour == 23 and ny.minute >= 35) or (ny.hour == 0 and ny.minute < 15)  # IBC's own restart
        restarted = self.conn.execute(
            "SELECT ts FROM events WHERE kind = 'gateway_restarted' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if nightly or (ok is not None and now - ok < GATEWAY_STALE):
            return
        if restarted and datetime.fromisoformat(restarted["ts"]) > now - RESTART_EVERY:
            return
        with transaction(self.conn):
            log_event(self.conn, "gateway_restarted", {"last_ok": ok.isoformat() if ok else None,
                                                       "error": str(exc) or repr(exc)}, now)
        try:
            self._restart()
        except Exception as rexc:
            log.warning("gateway restart failed: %r", rexc)

    def sync(self, now: datetime) -> list[int]:
        fills: list[int] = []
        try:
            gw = self.gateway()
            fills, touched = self._record_fills(gw, now)
            touched |= self._update_statuses(gw, now)
            self._cancel_orphans(gw, now)
            for sym in sorted(touched):
                self._follow_position(sym, now)
            self._trail_stops(now)
            self._ensure_stops(now)
            self.last_reconcile = self.reconcile(gw, now)
        except Exception as exc:
            self._broker_down(exc, now)
            try:
                self.close()
            except Exception:
                pass
            return fills
        if self._health:
            self._health.touch()
        return fills
