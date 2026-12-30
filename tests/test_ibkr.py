from datetime import timedelta

import pytest

from trader.broker.base import BracketRequest
from trader.broker.ibkr import (
    BrokerOrder, BrokerRejected, BrokerUnavailable, Execution, IBKRBroker, OrderSpec, check_paper,
)
from trader.limits import current_mode, set_mode
from trader.portfolio import load_account

from conftest import IN_SESSION


class FakeGateway:
    """IBKR as the adapter sees it: orders keyed by our local id, executions, positions, cash."""

    def __init__(self, cash: float = 10_000.0, account: str = "DU123") -> None:
        self.account = account
        self.start_cash = cash
        self.orders_: dict[int, dict] = {}
        self.execs: list[Execution] = []
        self.calls: list[tuple] = []
        self.reject: str | None = None
        self.extra_positions: dict[str, float] = {}
        self.n = 0

    def place(self, specs: list[OrderSpec]) -> dict[int, str]:
        for s in specs:
            self.orders_[s.local_id] = {"spec": s, "qty": s.qty, "stop": s.stop_price, "limit": s.limit_price,
                                        "status": "PreSubmitted" if s.parent_local_id else "Submitted", "filled": 0.0}
        self.calls.append(("place", [s.local_id for s in specs]))
        if self.reject:
            raise BrokerRejected(self.reject)
        return {s.local_id: f"perm{s.local_id}" for s in specs}

    def modify(self, local_id, qty=None, limit_price=None, stop_price=None) -> None:
        o = self.orders_[local_id]
        for k, v in (("qty", qty), ("limit", limit_price), ("stop", stop_price)):
            if v is not None:
                o[k] = v
        self.calls.append(("modify", local_id, qty, limit_price, stop_price))

    def cancel(self, local_id) -> None:
        self.calls.append(("cancel", local_id))
        for lid, o in self.orders_.items():
            if (lid == local_id or o["spec"].parent_local_id == local_id) and o["status"] in ("Submitted", "PreSubmitted"):
                o["status"] = "Cancelled"

    def fill(self, local_id: int, qty: float, price: float, ts, commission: float | None = 1.0) -> None:
        o = self.orders_[local_id]
        self.n += 1
        self.execs.append(Execution(f"e{self.n}", local_id, o["spec"].symbol, o["spec"].side, qty, price, commission, ts))
        o["filled"] += qty
        if o["filled"] >= o["qty"] - 1e-9:
            o["status"] = "Filled"
            for k in self.orders_.values():
                if k["spec"].parent_local_id == local_id and k["status"] == "PreSubmitted":
                    k["status"] = "Submitted"

    def orders(self):
        return {lid: BrokerOrder(lid, o["status"], o["filled"]) for lid, o in self.orders_.items()}

    def executions(self):
        return list(self.execs)

    def positions(self):
        pos = dict(self.extra_positions)
        for e in self.execs:
            pos[e.symbol] = pos.get(e.symbol, 0.0) + (e.qty if e.side == "BUY" else -e.qty)
        return {s: q for s, q in pos.items() if abs(q) > 1e-9}

    def cash(self):
        c = self.start_cash
        for e in self.execs:
            c += (-1 if e.side == "BUY" else 1) * e.qty * e.price - (e.commission or 0)
        return c

    def close(self):
        pass


@pytest.fixture
def gw():
    return FakeGateway()


@pytest.fixture
def ib(conn, data, gw):
    return IBKRBroker(conn, data, connect=lambda: gw)


def bracket(ib, now=IN_SESSION, **kw):
    req = dict(symbol="AAA", qty=10, entry_type="LIMIT", limit_price=101.0, stop=95.0, target=None,
               trail_pct=None, trail_after=None, decision_id=None, expires=now + timedelta(hours=4))
    req.update(kw)
    return ib.submit_bracket(BracketRequest(**req), now)


def orders(conn):
    return {r["id"]: r for r in conn.execute("SELECT * FROM orders")}


def test_bracket_goes_out_as_one_group_with_refs(ib, gw, conn):
    entry = bracket(ib, target=120.0)
    assert gw.calls == [("place", [entry, entry + 1, entry + 2])]
    specs = {lid: o["spec"] for lid, o in gw.orders_.items()}
    assert specs[entry].tif == "DAY" and specs[entry + 1].tif == "GTC"
    assert specs[entry + 1].parent_local_id == entry and specs[entry + 1].type == "STOP"
    assert specs[entry + 1].oca_group == specs[entry + 2].oca_group
    assert all(r["broker_ref"] for r in orders(conn).values())


def test_fill_journaled_once_with_broker_price_and_commission(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.37, IN_SESSION, commission=1.0)
    assert len(ib.sync(IN_SESSION)) == 1
    assert ib.sync(IN_SESSION + timedelta(minutes=1)) == []  # same execution is not journaled twice
    f = conn.execute("SELECT * FROM fills").fetchone()
    assert (f["price"], f["commission"], f["exec_id"]) == (100.37, 1.0, "e1")
    o = orders(conn)
    assert o[entry]["status"] == "FILLED" and o[entry + 1]["status"] == "WORKING"
    assert ib.last_reconcile["positions_ok"] and "cash_diff" not in ib.last_reconcile
    assert current_mode(conn)[0] == "ACTIVE"


def test_missing_commission_is_estimated_at_once(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION, commission=None)
    assert len(ib.sync(IN_SESSION + timedelta(seconds=30))) == 1  # no waiting: IBKR already holds the shares
    assert conn.execute("SELECT commission FROM fills").fetchone()[0] == 1.0  # IBKR Fixed minimum
    assert ib.last_reconcile["positions_ok"] and current_mode(conn)[0] == "ACTIVE"


def test_filled_at_ibkr_before_executions_arrive_keeps_children(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    real = gw.execs
    gw.execs = []  # status already says Filled, executions not delivered yet
    ib.sync(IN_SESSION)
    o = orders(conn)
    assert o[entry]["status"] == "WORKING" and o[entry + 1]["status"] == "PENDING"
    gw.execs = real
    ib.sync(IN_SESSION + timedelta(minutes=1))
    o = orders(conn)
    assert o[entry]["status"] == "FILLED" and o[entry + 1]["status"] == "WORKING"
    assert len([r for r in o.values() if r["role"] == "STOP"]) == 1  # no restored duplicate


def test_order_closed_in_journal_but_live_at_ibkr_is_cancelled(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (entry + 1,))
    ib.sync(IN_SESSION + timedelta(minutes=1))
    assert gw.orders_[entry + 1]["status"] == "Cancelled"
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'orphan_cancelled'").fetchone()[0] == 1


def test_limit_far_above_market_is_capped(ib, gw, conn, data):
    data.prices["AAA"] = 100.0
    entry = bracket(ib, limit_price=104.0)
    assert gw.orders_[entry]["limit"] == 102.0 and orders(conn)[entry]["limit_price"] == 102.0


def test_add_grows_stop_at_broker(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    add = ib.submit_add("AAA", 5, "MARKET", None, None, None, IN_SESSION)
    gw.fill(add, 5, 102.0, IN_SESSION)
    ib.sync(IN_SESSION)
    assert gw.orders_[entry + 1]["qty"] == 15 and orders(conn)[entry + 1]["qty"] == 15


def test_full_exit_cancels_protection_before_selling(ib, gw, conn):
    entry = bracket(ib, target=120.0)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    gw.calls.clear()
    exit_id = ib.submit_exit("AAA", 10, None, IN_SESSION)
    assert gw.calls == [("cancel", entry + 1), ("cancel", entry + 2), ("place", [exit_id])]
    gw.fill(exit_id, 10, 99.0, IN_SESSION)
    ib.sync(IN_SESSION)
    assert load_account(conn).positions == {}
    assert ib.last_reconcile["positions_ok"]


def test_partial_exit_shrinks_protection(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    ib.submit_exit("AAA", 4, None, IN_SESSION)
    assert gw.orders_[entry + 1]["qty"] == 6


def test_position_mismatch_pauses_only_when_it_persists(ib, gw, conn):
    gw.extra_positions["ZZZ"] = 3  # bought by hand in the paper account
    ib.sync(IN_SESSION)
    assert current_mode(conn)[0] == "ACTIVE"  # could be a gateway that has just reconnected
    ib.sync(IN_SESSION + timedelta(minutes=2))
    assert current_mode(conn)[0] == "ACTIVE"
    ib.sync(IN_SESSION + timedelta(minutes=4))
    mode, reason = current_mode(conn)
    assert mode == "PAUSED" and "ZZZ" in reason
    assert ib.last_reconcile["position_diffs"]["ZZZ"] == {"journal": 0.0, "ibkr": 3}


def _pause_by_mismatch(ib, gw, conn):
    gw.extra_positions["ZZZ"] = 3
    ib.sync(IN_SESSION)
    ib.sync(IN_SESSION + timedelta(minutes=4))
    assert current_mode(conn)[0] == "PAUSED"
    gw.extra_positions.clear()


def test_mismatch_pause_lifts_itself_when_the_match_lasts(ib, gw, conn):
    _pause_by_mismatch(ib, gw, conn)
    ib.sync(IN_SESSION + timedelta(minutes=5))
    ib.sync(IN_SESSION + timedelta(minutes=7))
    assert current_mode(conn)[0] == "PAUSED"
    ib.sync(IN_SESSION + timedelta(minutes=8))
    assert current_mode(conn) == ("ACTIVE", "позиции снова совпадают с IBKR")


@pytest.mark.parametrize("mode", ["PAUSED", "KILLED"])
def test_owner_pause_is_never_lifted_by_reconcile(ib, gw, conn, mode):
    _pause_by_mismatch(ib, gw, conn)
    set_mode(conn, mode, "пауза с сайта", IN_SESSION + timedelta(minutes=5))
    for m in (6, 10, 20):
        ib.sync(IN_SESSION + timedelta(minutes=m))
    assert current_mode(conn) == (mode, "пауза с сайта")


def test_unreachable_gateway_is_logged_not_fatal(conn, data):
    def down():
        raise BrokerUnavailable("connection refused")

    ib = IBKRBroker(conn, data, connect=down)
    assert ib.sync(IN_SESSION) == []
    assert ib.sync(IN_SESSION + timedelta(minutes=1)) == []
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'broker_unreachable'").fetchone()[0] == 1


def test_rejected_bracket_leaves_nothing_live(ib, gw, conn):
    gw.reject = "no trading permission"
    entry = bracket(ib)
    o = orders(conn)
    assert o[entry]["status"] == "REJECTED" and o[entry + 1]["status"] == "CANCELLED"
    assert ("cancel", entry) in gw.calls and gw.orders_[entry]["status"] == "Cancelled"


def test_vanished_stop_is_restored(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    gw.orders_[entry + 1]["status"] = "Cancelled"  # e.g. cancelled by hand in the paper account
    ib.sync(IN_SESSION + timedelta(minutes=1))
    o = orders(conn)
    assert o[entry + 1]["status"] == "CANCELLED"
    new = max(o)
    assert o[new]["role"] == "STOP" and o[new]["status"] == "WORKING" and o[new]["stop_price"] == 95.0
    assert gw.orders_[new]["status"] == "Submitted" and gw.orders_[new]["qty"] == 10


def test_trailing_stop_moves_at_broker(ib, gw, conn, data):
    entry = bracket(ib, trail_pct=5.0, trail_after=105.0)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    data.prices["AAA"] = 110.0
    ib.sync(IN_SESSION + timedelta(minutes=1))
    assert gw.orders_[entry + 1]["stop"] == pytest.approx(104.5)


def test_unfilled_day_entry_expires_with_children(ib, gw, conn):
    entry = bracket(ib, expires=IN_SESSION + timedelta(minutes=30))
    gw.cancel(entry)  # IBKR ends the day order itself
    ib.sync(IN_SESSION + timedelta(hours=1))
    o = orders(conn)
    assert o[entry]["status"] == "EXPIRED" and o[entry + 1]["status"] == "CANCELLED"


def test_live_account_refused_in_paper_mode():
    with pytest.raises(BrokerUnavailable):
        check_paper(FakeGateway(account="U765"), {"broker": "ibkr-paper"})


def test_reconcile_journaled_on_change_and_after_outage(conn, data, gw):
    state = {"up": True}

    def connect():
        if not state["up"]:
            raise BrokerUnavailable("down")
        return gw

    ib = IBKRBroker(conn, data, connect=connect)
    count = lambda: conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'reconcile'").fetchone()[0]
    ib.sync(IN_SESSION)
    ib.close()
    ib.sync(IN_SESSION + timedelta(minutes=1))
    assert count() == 1  # nothing changed, nothing new to say
    ib.close()
    state["up"] = False
    ib.sync(IN_SESSION + timedelta(minutes=2))
    state["up"] = True
    ib.sync(IN_SESSION + timedelta(minutes=3))
    assert count() == 2  # back after an outage: the site sees a fresh "all good"


def test_fractional_order_rejected_before_sending(ib, gw, conn):
    entry = bracket(ib, qty=1.5)
    assert gw.calls == []
    o = orders(conn)
    assert o[entry]["status"] == "REJECTED" and "дробные" in conn.execute(
        "SELECT payload FROM events WHERE kind = 'broker_error'").fetchone()[0]


class HangingGateway(FakeGateway):
    def orders(self):
        raise TimeoutError()


def test_sick_gateway_never_breaks_the_tick_and_gets_restarted(conn, data, tmp_path):
    health = tmp_path / "ibkr.ok"
    restarts = []
    gw = HangingGateway()
    ib = IBKRBroker(conn, data, connect=lambda: gw, health=health, restart=lambda: restarts.append(1))
    assert ib.sync(IN_SESSION) == []  # no exception
    assert restarts == [1]  # never been healthy → restart right away
    ib.sync(IN_SESSION + timedelta(minutes=5))
    assert restarts == [1]  # at most once per 20 minutes
    ib.sync(IN_SESSION + timedelta(minutes=21))
    assert restarts == [1, 1]
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'gateway_restarted'").fetchone()[0] == 2


def test_healthy_gateway_touches_heartbeat_and_short_outage_does_not_restart(conn, data, gw, tmp_path):
    import os, time

    health = tmp_path / "ibkr.ok"
    restarts = []
    state = {"up": True}

    def connect():
        if not state["up"]:
            raise BrokerUnavailable("down")
        return gw

    ib = IBKRBroker(conn, data, connect=connect, health=health, restart=lambda: restarts.append(1))
    ib.sync(IN_SESSION)
    ib.close()
    assert health.exists()
    os.utime(health, (IN_SESSION.timestamp(), IN_SESSION.timestamp()))
    state["up"] = False
    ib.sync(IN_SESSION + timedelta(minutes=5))
    assert restarts == []  # 5 minutes of trouble: wait
    ib.sync(IN_SESSION + timedelta(minutes=11))
    assert restarts == [1]


def test_no_restart_during_nightly_gateway_restart(conn, data, tmp_path):
    from datetime import datetime, timezone

    restarts = []
    ib = IBKRBroker(conn, data, connect=lambda: HangingGateway(), health=tmp_path / "ok",
                    restart=lambda: restarts.append(1))
    ib.sync(datetime(2026, 10, 15, 3, 45, tzinfo=timezone.utc))  # 23:45 New York
    assert restarts == []


def test_empty_positions_right_after_reconnect_do_not_pause(ib, gw, conn):
    entry = bracket(ib)
    gw.fill(entry, 10, 100.0, IN_SESSION)
    ib.sync(IN_SESSION)
    real = gw.execs
    gw.execs = []  # gateway just restarted: no positions loaded yet
    ib.sync(IN_SESSION + timedelta(minutes=1))
    gw.execs = real
    ib.sync(IN_SESSION + timedelta(minutes=2))
    ib.sync(IN_SESSION + timedelta(minutes=6))
    assert current_mode(conn)[0] == "ACTIVE"
