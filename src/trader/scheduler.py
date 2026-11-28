"""One clock for everything. `trader tick` runs every minute (systemd timer) and decides what is due.

Times come from the NYSE calendar, so holidays, early closes and daylight-saving gaps between New York and the local time zone
are handled without separate timers:
- morning analyst: from 90 minutes before the open; its report executes when the no-buys window after
  the open ends (limit `no_buys_after_open_min`, at least 5 minutes);
- intraday reviews: during the session, on a big price move or material news for a held stock;
- news check: every 15 minutes during the session (separate unit, it calls a small model);
- evening analyst: 30 minutes after the close, when there are closed trades to review or the week ends;
- guardian: every tick.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from . import calendar
from .analyst import evening_due, is_last_session_of_week, run_dir, run_id_for
from .broker.base import Broker
from .db import log_event, transaction
from .decisions import AnalystReport
from .engine import apply_report, buy_block, free_cash, guard_tick, open_entries, top_up
from .limits import current_limits
from .marketdata import MarketData
from .portfolio import load_account

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")

ANALYST_LEAD = timedelta(minutes=90)
EXECUTE_AFTER_OPEN = timedelta(minutes=5)  # at the earliest; later if the no-buys-after-open limit is longer
EXECUTE_GRACE = timedelta(minutes=55)      # a report later than this after the execution time is skipped
INTRADAY_START = timedelta(minutes=15)  # after the open: let the opening auction settle
INTRADAY_STOP = timedelta(minutes=20)   # before the close: no new reviews
REVIEW_STALE = timedelta(minutes=30)
EVENING_DELAY = timedelta(minutes=30)
NEWS_EVERY_MIN = 15
MAX_INVEST_ROUNDS = 3              # extra analyst searches per day when free cash is above the limit
INVEST_GAP = timedelta(minutes=10)  # let the last round's orders fill before judging the cash again
NEW_IDEA_MIN_PCT = 5.0             # free cash below this share of equity goes to held stocks instead

Starter = Callable[[str], None]


def _event_for_run(conn: sqlite3.Connection, kind: str, run_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM events WHERE kind = ? AND json_extract(payload, '$.run_id') = ? LIMIT 1", (kind, run_id)
    ).fetchone() is not None


def start_unit(name: str) -> None:
    subprocess.run(["systemctl", "--user", "start", "--no-block", name], check=True)


def start_analyst_unit(kind: str) -> None:
    start_unit(f"trader-analyst@{kind}.service")


def tick(conn: sqlite3.Connection, broker: Broker, data: MarketData, now: datetime,
         start_analyst: Starter = start_analyst_unit, start_news: Callable[[], None] | None = None) -> dict:
    result: dict = {}
    try:
        result["guard"] = guard_tick(conn, broker, data, now)
    except Exception as exc:  # the schedule below must still run
        log.exception("guard failed")
        result["guard_error"] = repr(exc)

    day = now.astimezone(NY).date()
    if not calendar.is_session(day):
        return result
    open_t, close_t = calendar.session_bounds(day)
    for step in (_morning, _intraday, _invest, _evening, _audit):
        try:
            step(conn, broker, data, now, day, open_t, close_t, start_analyst, start_news, result)
        except Exception as exc:
            log.exception("%s failed", step.__name__)
            result[f"{step.__name__}_error"] = repr(exc)
    return result


# ---- morning ------------------------------------------------------------------------------------

def _morning(conn, broker, data, now, day, open_t, close_t, start_analyst, start_news, result) -> None:
    rid = run_id_for(day)
    execute_at = open_t + max(EXECUTE_AFTER_OPEN, timedelta(minutes=current_limits(conn).no_buys_after_open_min))
    deadline = execute_at + EXECUTE_GRACE
    if open_t - ANALYST_LEAD <= now < deadline and not _event_for_run(conn, "analyst_started", rid):
        start_analyst("morning")
        result["analyst"] = "started"

    if _event_for_run(conn, "report_received", rid) or _event_for_run(conn, "report_skipped", rid):
        return
    if now < execute_at:
        return
    report = run_dir(day) / "report.json"
    finished = _event_for_run(conn, "analyst_finished", rid)
    if finished and report.exists():
        _apply(conn, broker, data, rid, report.read_text(), now, result, "executed")
    elif now > deadline or finished:
        reason = "аналитик не успел к сроку" if not finished else "аналитик не записал report.json"
        with transaction(conn):
            log_event(conn, "report_skipped", {"run_id": rid, "reason": reason}, now)
        result["skipped"] = reason


def _apply(conn, broker, data, rid, raw, now, result, key, check: Callable[[AnalystReport], str | None] | None = None):
    try:
        if check:
            problem = check(AnalystReport.model_validate_json(raw))
            if problem:
                raise ValueError(problem)
        verdicts = apply_report(conn, broker, data, raw, now)
        result[key] = [(v.decision.action, v.decision.symbol, v.approved, v.reason) for v in verdicts]
    except Exception as exc:
        with transaction(conn):
            log_event(conn, "report_skipped", {"run_id": rid, "reason": f"ошибка исполнения: {exc!r}"[:2000]}, now)
        result[f"{key}_error"] = repr(exc)


# ---- intraday -----------------------------------------------------------------------------------

def _requests_today(conn, day) -> list[dict]:
    return [json.loads(r["payload"]) | {"ts": r["ts"]} for r in conn.execute(
        "SELECT ts, payload FROM events WHERE kind = 'review_requested' AND json_extract(payload,'$.session') = ? ORDER BY id",
        (day.isoformat(),))]


def _reference_price(conn, symbol: str, day, requests: list[dict]) -> float | None:
    """Last price a review looked at today, else the previous close, else today's entry price."""
    for req in reversed(requests):
        for t in req["triggers"]:
            if t["symbol"] == symbol and t.get("price"):
                return t["price"]
    row = conn.execute(
        "SELECT positions FROM equity_snapshots WHERE kind = 'close' AND session < ? ORDER BY id DESC LIMIT 1",
        (day.isoformat(),)).fetchone()
    if row:
        pos = json.loads(row["positions"]).get(symbol)
        if pos:
            return pos["price"]
    fill = conn.execute(
        "SELECT price FROM fills WHERE symbol = ? AND side = 'BUY' ORDER BY id DESC LIMIT 1", (symbol,)).fetchone()
    return fill["price"] if fill else None


def _intraday(conn, broker, data, now, day, open_t, close_t, start_analyst, start_news, result) -> None:
    requests = _requests_today(conn, day)
    # 1. execute finished reviews
    for req in requests:
        rid = req["run_id"]
        if not _event_for_run(conn, "analyst_finished", rid):
            continue
        if _event_for_run(conn, "report_received", rid) or _event_for_run(conn, "report_skipped", rid):
            continue
        report = run_dir(day, rid) / "report.json"
        if not report.exists():
            with transaction(conn):
                log_event(conn, "report_skipped", {"run_id": rid, "reason": "аналитик не записал report.json"}, now)
            continue
        allowed = set(req["symbols"])

        def check(rep: AnalystReport, allowed=allowed) -> str | None:
            for d in rep.decisions:
                if d.action == "BUY":
                    return "во внеплановом разборе новые покупки запрещены"
                if d.symbol not in allowed:
                    return f"{d.symbol} не входит в разбор ({', '.join(sorted(allowed))})"
            return None

        _apply(conn, broker, data, rid, report.read_text(), now, result, "intraday_executed", check)

    if not (open_t + INTRADAY_START <= now <= close_t - INTRADAY_STOP):
        return
    limits = current_limits(conn)
    # 2. news check runs in its own unit every 15 minutes
    if limits.news_reviews and start_news and now.minute % NEWS_EVERY_MIN == 0:
        start_news()
        result["news_check"] = "started"

    # 3. new review request
    if len(requests) >= limits.max_intraday_reviews:
        return
    busy = [r for r in requests if not _event_for_run(conn, "analyst_finished", r["run_id"])
            and now - datetime.fromisoformat(r["ts"]) < REVIEW_STALE]
    if busy:
        return
    acct = load_account(conn)
    if not acct.positions:
        return
    triggers: dict[str, dict] = {}
    quotes = data.quotes(sorted(acct.positions), now)
    for sym in sorted(acct.positions):
        q = quotes.get(sym)
        ref = _reference_price(conn, sym, day, requests)
        if q is None or not ref:
            continue
        move = (q.price / ref - 1) * 100
        if abs(move) >= limits.review_move_pct:
            triggers[sym] = {"symbol": sym, "kind": "move", "price": q.price,
                             "detail": f"цена {q.price:.2f}: {move:+.2f}% от {ref:.2f} (вчерашнее закрытие или прошлый разбор)"}
    already = {(r["run_id"], t["symbol"]) for r in requests for t in r["triggers"]}
    for r in conn.execute(
        "SELECT id, payload FROM events WHERE kind = 'news_material' AND json_extract(payload,'$.session') = ? ORDER BY id",
        (day.isoformat(),)):
        p = json.loads(r["payload"])
        if p.get("handled_by") or any(t.get("news_event") == r["id"] for req in requests for t in req["triggers"]):
            continue
        sym = p["symbol"]
        if sym not in acct.positions:
            continue
        q = quotes.get(sym)
        t = triggers.setdefault(sym, {"symbol": sym, "kind": "news", "price": q.price if q else None, "detail": ""})
        t["kind"] = "news" if t["kind"] == "news" else "move+news"
        t["detail"] = (t["detail"] + " · " if t["detail"] else "") + f"новость: {p['summary']}"
        t["headlines"] = p["headlines"]
        t["news_event"] = r["id"]
    if not triggers:
        return
    rid = run_id_for(day, "intraday", now.astimezone(NY).strftime("%H%M"))
    req = {"run_id": rid, "session": day.isoformat(), "symbols": sorted(triggers), "triggers": list(triggers.values())}
    with transaction(conn):
        log_event(conn, "review_requested", req, now)
    start_analyst("intraday")
    result["review_requested"] = req


# ---- invest: user rule "no more than max_free_cash idle" ------------------------------------

def _invest(conn, broker, data, now, day, open_t, close_t, start_analyst, start_news, result) -> None:
    lim = current_limits(conn)
    reqs = [json.loads(r["payload"]) | {"ts": r["ts"]} for r in conn.execute(
        "SELECT ts, payload FROM events WHERE kind = 'invest_requested' AND json_extract(payload,'$.session') = ? ORDER BY id",
        (day.isoformat(),))]
    # 1. execute finished rounds: only buys
    for req in reqs:
        rid = req["run_id"]
        if not _event_for_run(conn, "analyst_finished", rid):
            continue
        if _event_for_run(conn, "report_received", rid) or _event_for_run(conn, "report_skipped", rid):
            continue
        report = run_dir(day, rid) / "report.json"
        if not report.exists():
            with transaction(conn):
                log_event(conn, "report_skipped", {"run_id": rid, "reason": "аналитик не записал report.json"}, now)
            continue

        def check(rep: AnalystReport) -> str | None:
            bad = [d.action for d in rep.decisions if d.action not in ("BUY", "ADD")]
            return f"в круге доинвестирования только BUY и ADD, а не {bad[0]}" if bad else None

        _apply(conn, broker, data, rid, report.read_text(), now, result, "invest_executed", check)

    # 2. is there idle cash above the limit, and may we buy?
    morning = run_id_for(day)
    if not (_event_for_run(conn, "report_received", morning) or _event_for_run(conn, "report_skipped", morning)):
        return  # the morning plan comes first
    if now > close_t - INTRADAY_STOP or buy_block(conn, data, now):
        return
    acct = load_account(conn)
    quotes = data.quotes(sorted(acct.positions), now) if acct.positions else {}
    prices = {s: q.price for s, q in quotes.items()}
    if not all(s in prices for s in acct.positions):
        return
    cash = free_cash(conn, prices)
    if cash <= lim.max_free_cash:
        return
    for req in reqs:
        done = _event_for_run(conn, "report_received", req["run_id"]) or _event_for_run(conn, "report_skipped", req["run_id"])
        if not done and now - datetime.fromisoformat(req["ts"]) < timedelta(seconds=TIMEOUT_INVEST_S):
            return  # a round is still working
    last = conn.execute(
        "SELECT ts FROM events WHERE kind IN ('report_received','report_skipped') AND "
        "json_extract(payload,'$.run_id') LIKE ? ORDER BY id DESC LIMIT 1", (f"{day.isoformat()}-invest%",)).fetchone()
    if last and now - datetime.fromisoformat(last["ts"]) < INVEST_GAP:
        return
    equity = acct.equity(prices)
    slots_used = len(set(acct.positions) | {e.symbol for e in open_entries(conn, prices)})
    room_for_new = slots_used < lim.max_positions
    if room_for_new and cash >= equity * NEW_IDEA_MIN_PCT / 100 and len(reqs) < MAX_INVEST_ROUNDS:
        rid = run_id_for(day, "invest", now.astimezone(NY).strftime("%H%M"))
        req = {"run_id": rid, "session": day.isoformat(), "round": len(reqs) + 1, "free_cash": round(cash, 2),
               "max_free_cash": lim.max_free_cash}
        with transaction(conn):
            log_event(conn, "invest_requested", req, now)
        start_analyst("invest")
        result["invest_requested"] = req
        return
    bought = top_up(conn, broker, data, now)  # remainder too small for a new idea, no free slot, or rounds used up
    if bought:
        result["top_up"] = bought


TIMEOUT_INVEST_S = 35 * 60


# ---- evening ------------------------------------------------------------------------------------

def _evening(conn, broker, data, now, day, open_t, close_t, start_analyst, start_news, result) -> None:
    if now < close_t + EVENING_DELAY:
        return
    rid = run_id_for(day, "evening")
    if _event_for_run(conn, "analyst_started", rid) or _event_for_run(conn, "evening_skipped", rid):
        return
    trades, weekly = evening_due(conn, day)
    if not trades and not weekly:
        with transaction(conn):
            log_event(conn, "evening_skipped", {"run_id": rid, "reason": "нет закрытых сделок, не конец недели"}, now)
        return
    start_analyst("evening")
    result["evening"] = {"trades": len(trades), "weekly": weekly}


# ---- audit: last session of the week, after the evening run is done --------------------------------

def _audit(conn, broker, data, now, day, open_t, close_t, start_analyst, start_news, result) -> None:
    if not is_last_session_of_week(day) or now < close_t + EVENING_DELAY:
        return
    rid = run_id_for(day, "audit")
    if _event_for_run(conn, "analyst_started", rid):
        return
    evening = run_id_for(day, "evening")
    if not (_event_for_run(conn, "analyst_finished", evening) or _event_for_run(conn, "evening_skipped", evening)):
        return  # the audit reads the evening's reviews and playbook, so it waits for them
    start_analyst("audit")
    result["audit"] = "started"
