"""Glue: turn an analyst report into orders, and watch the account during the session."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

from pydantic import ValidationError

from . import calendar
from .broker.base import Broker, BracketRequest
from .db import iso, log_event, transaction
from .decisions import Add, AnalystReport, Buy, Hold, Sell
from .limits import current_limits, current_mode, set_mode
from .marketdata import MarketData
from .portfolio import load_account
from .risk import ENTRY_SLIPPAGE_BUFFER, OpenEntry, Protection, RiskInput, Verdict, evaluate

log = logging.getLogger(__name__)
BENCHMARKS = ("SPY", "QQQ")


# ---- state helpers ------------------------------------------------------------------------------

def held_sectors(conn: sqlite3.Connection, symbols: list[str]) -> dict[str, str]:
    out = {}
    for sym in symbols:
        row = conn.execute(
            "SELECT body FROM decisions WHERE symbol = ? AND action = 'BUY' AND status = 'APPROVED' ORDER BY id DESC LIMIT 1",
            (sym,),
        ).fetchone()
        if row:
            body = json.loads(row["body"])
            out[sym] = body.get("resolved_sector") or body.get("sector") or "Unknown"
    return out


def protection(conn: sqlite3.Connection) -> dict[str, Protection]:
    out: dict[str, Protection] = {}
    for r in conn.execute(
        "SELECT symbol, role, stop_price, limit_price FROM orders WHERE role IN ('STOP','TARGET') AND status = 'WORKING'"
    ):
        cur = out.get(r["symbol"], Protection(None, None))
        if r["role"] == "STOP":
            cur = Protection(r["stop_price"], cur.target)
        else:
            cur = Protection(cur.stop, r["limit_price"])
        out[r["symbol"]] = cur
    return out


def open_entries(conn: sqlite3.Connection, last_prices: dict[str, float]) -> list[OpenEntry]:
    rows = conn.execute(
        "SELECT o.symbol, o.qty, o.limit_price, d.body FROM orders o LEFT JOIN decisions d ON d.id = o.decision_id "
        "WHERE o.role = 'ENTRY' AND o.status IN ('PENDING','WORKING')"
    ).fetchall()
    out = []
    for r in rows:
        body = json.loads(r["body"]) if r["body"] else {}
        ref = r["limit_price"] or last_prices.get(r["symbol"]) or body.get("reference_price") or 0.0
        out.append(OpenEntry(r["symbol"], r["qty"], ref, body.get("resolved_sector") or body.get("sector")))
    return out


def peak_equity(conn: sqlite3.Connection, deposits: float) -> float:
    row = conn.execute("SELECT MAX(equity) AS m FROM equity_snapshots").fetchone()
    return max(row["m"] or 0.0, deposits)


def day_start_equity(conn: sqlite3.Connection, session: str, fallback: float) -> float:
    row = conn.execute(
        "SELECT equity FROM equity_snapshots WHERE session < ? AND kind = 'close' ORDER BY id DESC LIMIT 1",
        (session,),
    ).fetchone()
    return row["equity"] if row else fallback


# ---- applying analyst decisions -----------------------------------------------------------------

def parse_report(raw: str) -> AnalystReport:
    return AnalystReport.model_validate_json(raw)


def build_risk_input(conn: sqlite3.Connection, data: MarketData, report: AnalystReport, now: datetime):
    session = calendar.next_session(now.date())
    acct = load_account(conn)
    symbols = sorted(set(acct.positions) | {d.symbol for d in report.decisions} | set(BENCHMARKS))
    quotes = data.quotes(symbols, now)
    profiles = {d.symbol: data.profile(d.symbol) for d in report.decisions if isinstance(d, (Buy, Add))}
    prices = {s: q.price for s, q in quotes.items()}
    equity_guess = acct.equity(prices) if all(s in prices for s in acct.positions) else acct.deposits
    mode, _ = current_mode(conn)
    open_now = calendar.session_of(now)
    since_open = (now - calendar.session_bounds(open_now)[0]).total_seconds() / 60 if open_now else None
    inp = RiskInput(
        report=report, limits=current_limits(conn), mode=mode, account=acct, quotes=quotes, profiles=profiles,
        held_sectors=held_sectors(conn, list(acct.positions)), protection=protection(conn),
        open_entries=open_entries(conn, prices), day_start_equity=day_start_equity(conn, session.isoformat(), equity_guess),
        peak_equity=peak_equity(conn, acct.deposits), today=session, minutes_since_open=since_open,
    )
    return inp, session


def preview_report(conn: sqlite3.Connection, data: MarketData, raw: str, now: datetime) -> tuple[list[Verdict], dict]:
    """Dry run for the analyst: what the risk engine would do with this report right now. Writes nothing."""
    report = parse_report(raw)
    inp, _ = build_risk_input(conn, data, report, now)
    return evaluate(inp)


def apply_report(conn: sqlite3.Connection, broker: Broker, data: MarketData, raw: str, now: datetime) -> list[Verdict]:
    try:
        report = parse_report(raw)
    except ValidationError as exc:
        with transaction(conn):
            log_event(conn, "report_invalid", {"errors": json.loads(exc.json())}, now)
        raise

    inp, session = build_risk_input(conn, data, report, now)
    verdicts, state = evaluate(inp)
    limits, profiles = inp.limits, inp.profiles
    prices = {s: q.price for s, q in inp.quotes.items()}
    _, session_close = calendar.session_bounds(session)

    with transaction(conn):
        log_event(conn, "report_received", {
            "run_id": report.run_id, "market_view": report.market_view, "watchlist": report.watchlist,
            "risk_state": state, "limits_in_force": limits.model_dump(),
        }, now)
    for v in verdicts:
        d = v.decision
        body = d.model_dump()
        if isinstance(d, Buy):
            prof = profiles.get(d.symbol)
            body["resolved_sector"] = (prof.sector if prof and prof.sector else None) or d.sector
            body["reference_price"] = prices.get(d.symbol)
        body["risk_notes"] = v.notes
        body["approved_qty"] = v.qty
        with transaction(conn):
            cur = conn.execute(
                "INSERT INTO decisions (ts, run_id, symbol, action, body, status, reason) VALUES (?,?,?,?,?,?,?)",
                (iso(now), report.run_id, d.symbol, d.action, json.dumps(body, ensure_ascii=False),
                 "APPROVED" if v.approved else "REJECTED", v.reason),
            )
            decision_id = cur.lastrowid
            log_event(conn, "decision", {"id": decision_id, "symbol": d.symbol, "action": d.action,
                                         "approved": v.approved, "reason": v.reason}, now)
        if not v.approved:
            continue
        if isinstance(d, Buy):
            broker.submit_bracket(BracketRequest(
                symbol=d.symbol, qty=v.qty, entry_type=d.entry_type, limit_price=d.limit_price,
                stop=d.stop, target=d.target, trail_pct=d.trail_pct, trail_after=d.trail_after, decision_id=decision_id,
                expires=session_close if d.entry_type == "LIMIT" else None,
            ), now)
        elif isinstance(d, Add):
            current = protection(conn).get(d.symbol, Protection(None, None))
            if d.stop != current.stop or d.target is not None:
                broker.modify_protection(d.symbol, d.stop, d.target, now)
            broker.submit_add(d.symbol, v.qty, d.entry_type, d.limit_price, decision_id,
                              session_close if d.entry_type == "LIMIT" else None, now)
        elif isinstance(d, Sell):
            broker.submit_exit(d.symbol, v.qty, decision_id, now)
        elif isinstance(d, Hold) and d.changes_protection:
            broker.modify_protection(d.symbol, d.new_stop, d.new_target, now,
                                     trail_pct=d.new_trail_pct, trail_after=d.new_trail_after)
    return verdicts


# ---- free cash (user rule: at most `max_free_cash` dollars idle) ------------------------------

FEE_RESERVE = 1.0  # IBKR minimum commission per order


def free_cash(conn: sqlite3.Connection, prices: dict[str, float]) -> float:
    """Cash not yet promised to an unfilled buy order."""
    acct = load_account(conn)
    reserved = sum(e.qty * e.reserve_price * (1 + ENTRY_SLIPPAGE_BUFFER) for e in open_entries(conn, prices))
    return acct.cash - reserved


def buy_block(conn: sqlite3.Connection, data: MarketData, now: datetime) -> str | None:
    """Why buying is not allowed right now (protections always win over the free-cash rule), or None."""
    report = AnalystReport.model_validate({"run_id": "cash-check", "decisions": [],
                                           "market_view": "Проверка: можно ли сейчас покупать на свободные деньги."})
    inp, _ = build_risk_input(conn, data, report, now)
    _, state = evaluate(inp)
    if state["buy_block"]:
        return state["buy_block"]
    if inp.minutes_since_open is None:
        return "рынок закрыт"
    return None


def top_up(conn: sqlite3.Connection, broker: Broker, data: MarketData, now: datetime) -> dict[str, int]:
    """Put leftover cash into held stocks, whole shares, within every limit. Returns shares bought per symbol.

    Used for the remainder that is too small for a new idea: the analyst finds new stocks first.
    """
    lim = current_limits(conn)
    if buy_block(conn, data, now):
        return {}
    acct = load_account(conn)
    if not acct.positions:
        return {}
    quotes = data.quotes(sorted(acct.positions), now)
    prices = {s: q.price for s, q in quotes.items()}
    if not all(s in prices for s in acct.positions):
        return {}
    equity = acct.equity(prices)
    budget = free_cash(conn, prices)
    if budget <= lim.max_free_cash:
        return {}
    prot = protection(conn)
    pending = {e.symbol for e in open_entries(conn, prices)}
    sectors = held_sectors(conn, list(acct.positions))
    exposure: dict[str, float] = {}
    for s, p in acct.positions.items():
        exposure[sectors.get(s, "Unknown")] = exposure.get(sectors.get(s, "Unknown"), 0.0) + p.qty * prices[s]
    eligible = {}
    for s, p in acct.positions.items():
        px, stop = prices[s], prot.get(s, Protection(None, None)).stop
        if s in pending or stop is None or px <= stop or px < lim.min_price:
            continue
        if not lim.allow_average_down and px < p.avg_cost:
            continue
        prof = data.profile(s)
        if prof.next_earnings and prof.next_earnings >= calendar.session_of(now):
            if len(calendar.sessions_between(calendar.session_of(now), prof.next_earnings)) - 1 <= lim.earnings_blackout_days:
                continue
        eligible[s] = (px, stop, p.qty)
    buy: dict[str, int] = {}
    while True:
        fits = []
        for s, (px, stop, qty) in eligible.items():
            n = buy.get(s, 0) + 1
            fee = FEE_RESERVE if s not in buy else 0.0
            if px * (1 + ENTRY_SLIPPAGE_BUFFER) + fee > budget:
                continue
            if (qty + n) * px > equity * lim.max_position_pct / 100:
                continue
            sec = sectors.get(s, "Unknown")
            if exposure.get(sec, 0.0) + px > equity * lim.max_sector_pct / 100:
                continue
            if n * (px - stop) > equity * lim.risk_per_trade_pct / 100:
                continue
            fits.append((px, s, fee))
        if not fits or budget <= lim.max_free_cash:
            break
        px, s, fee = max(fits)  # biggest share that still fits leaves the smallest remainder
        buy[s] = buy.get(s, 0) + 1
        budget -= px * (1 + ENTRY_SLIPPAGE_BUFFER) + fee
        sec = sectors.get(s, "Unknown")
        exposure[sec] = exposure.get(sec, 0.0) + px
    for s, n in buy.items():
        broker.submit_add(s, n, "MARKET", None, None, None, now)
    if buy:
        with transaction(conn):
            log_event(conn, "cash_top_up", {"shares": buy, "cash_left": round(budget, 2)}, now)
    return buy


# ---- guardian -----------------------------------------------------------------------------------

def kill_all(conn: sqlite3.Connection, broker: Broker, reason: str, now: datetime) -> None:
    set_mode(conn, "KILLED", reason, now)
    broker.cancel_open_entries(now, reason)
    for sym, pos in load_account(conn).positions.items():
        exiting = conn.execute(
            "SELECT 1 FROM orders WHERE symbol = ? AND role = 'EXIT' AND status IN ('PENDING','WORKING')", (sym,)
        ).fetchone()
        if not exiting:
            broker.submit_exit(sym, pos.qty, None, now)


def guard_tick(conn: sqlite3.Connection, broker: Broker, data: MarketData, now: datetime) -> dict:
    """One pass of the guardian. Safe to run every minute, around the clock."""
    fills = broker.sync(now)
    acct = load_account(conn)
    symbols = sorted(set(acct.positions) | set(BENCHMARKS))
    session = calendar.session_of(now)
    result: dict = {"fills": fills, "session": session.isoformat() if session else None}
    if session is None:
        return result
    quotes = data.quotes(symbols, now)
    prices = {s: q.price for s, q in quotes.items()}
    if not all(s in prices for s in acct.positions):
        result["warning"] = "missing prices"
        return result
    equity = acct.equity(prices)
    peak = peak_equity(conn, acct.deposits)
    drawdown = (1 - equity / peak) * 100 if peak > 0 else 0.0
    result.update(equity=equity, drawdown_pct=drawdown)

    limits = current_limits(conn)
    mode, _ = current_mode(conn)
    if mode != "KILLED" and drawdown >= limits.drawdown_kill_pct:
        kill_all(conn, broker, f"просадка {drawdown:.2f}% ≥ {limits.drawdown_kill_pct}%", now)
        result["killed"] = True

    _, close = calendar.session_bounds(session)
    snap_kind = None
    have = {r["kind"] for r in conn.execute("SELECT kind FROM equity_snapshots WHERE session = ?", (session.isoformat(),))}
    open_t, _ = calendar.session_bounds(session)
    benchmarks_in = all(b in prices for b in BENCHMARKS)
    # wait for the first index prices after the open (at most 15 minutes), so the chart has a base
    if "open" not in have and (benchmarks_in or (now - open_t).total_seconds() > 15 * 60):
        snap_kind = "open"
    elif (close - now).total_seconds() <= 120 and "close" not in have:
        snap_kind = "close"
    if snap_kind:
        snapshot(conn, session.isoformat(), snap_kind, acct, prices, now)
        result["snapshot"] = snap_kind
    return result


def snapshot(conn, session: str, kind: str, acct, prices: dict[str, float], now: datetime) -> None:
    positions = {s: {"qty": p.qty, "price": prices[s], "avg_cost": p.avg_cost} for s, p in acct.positions.items()}
    bench = {b: prices.get(b) for b in BENCHMARKS}
    with transaction(conn):
        conn.execute(
            "INSERT INTO equity_snapshots (ts, session, kind, equity, cash, positions, benchmarks) VALUES (?,?,?,?,?,?,?)",
            (iso(now), session, kind, acct.equity(prices), acct.cash, json.dumps(positions), json.dumps(bench)),
        )
