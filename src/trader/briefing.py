"""The analyst's morning brief: everything it must know about our own book, as plain facts.

Each analyst run starts with no memory. This document is its memory: account, positions with their
original theses, protection levels, what happened to the last decisions, closed trades, limits.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import calendar
from .engine import BENCHMARKS, open_entries, peak_equity, protection
from .limits import current_limits, current_mode, describe
from .marketdata import MarketData
from .portfolio import closed_trades, load_account
from .settings import TZ, TZ_LABEL

NY = ZoneInfo("America/New_York")


def _thesis(conn: sqlite3.Connection, symbol: str) -> tuple[dict | None, list[dict]]:
    """Original BUY decision of the current holding and later ADD/HOLD notes."""
    rows = conn.execute(
        "SELECT ts, action, body FROM decisions WHERE symbol = ? AND status = 'APPROVED' ORDER BY id", (symbol,)
    ).fetchall()
    entry, notes = None, []
    for r in rows:
        body = json.loads(r["body"])
        if r["action"] == "BUY":
            entry, notes = {"ts": r["ts"], **body}, []
        elif r["action"] in ("ADD", "HOLD"):
            notes.append({"ts": r["ts"][:10], "action": r["action"], "text": body.get("reason") or body.get("note")})
    return entry, notes


def _fmt(x: float | None, nd: int = 2) -> str:
    return "—" if x is None else f"{x:,.{nd}f}"


def build_brief(conn: sqlite3.Connection, data: MarketData, now: datetime, playbook: str | None = None) -> str:
    session = calendar.next_session(now.astimezone(NY).date())
    open_t, close_t = calendar.session_bounds(session)
    acct = load_account(conn)
    quotes = data.quotes(sorted(set(acct.positions) | set(BENCHMARKS)), now)
    prices = {s: q.price for s, q in quotes.items()}
    have_all = all(s in prices for s in acct.positions)
    equity = acct.equity(prices) if have_all else None
    peak = peak_equity(conn, acct.deposits)
    mode, mode_reason = current_mode(conn)
    limits = current_limits(conn)
    prot = protection(conn)

    L: list[str] = []
    L.append(f"# Утренняя сводка — сессия {session}")
    L.append("")
    L.append(f"Сейчас {now.astimezone(TZ):%Y-%m-%d %H:%M} ({TZ_LABEL}). Открытие NYSE {open_t.astimezone(TZ):%H:%M}, "
             f"закрытие {close_t.astimezone(TZ):%H:%M} ({TZ_LABEL}).")
    L.append(f"Режим торговли: **{mode}** ({mode_reason}).")
    L.append("")
    L.append("## Счёт")
    first = conn.execute("SELECT benchmarks, ts FROM equity_snapshots ORDER BY id LIMIT 1").fetchone()
    L.append(f"- Капитал: ${_fmt(equity)} (депозиты ${_fmt(acct.deposits)}), свободные деньги ${_fmt(acct.cash)}")
    if equity is not None:
        L.append(f"- Доходность с начала: {(equity / acct.deposits - 1) * 100:+.2f}%; от пика ${_fmt(peak)}: "
                 f"{(equity / peak - 1) * 100:+.2f}%")
    if first:
        bench0 = json.loads(first["benchmarks"])
        parts = [f"{b} {(prices[b] / bench0[b] - 1) * 100:+.2f}%" for b in BENCHMARKS if bench0.get(b) and b in prices]
        if parts:
            L.append(f"- Индексы с {first['ts'][:10]}: " + ", ".join(parts))
    L.append(f"- Зафиксированный результат по закрытым сделкам: ${_fmt(acct.realized)}")
    L.append("")

    L.append("## Позиции")
    if not acct.positions:
        L.append("Позиций нет.")
    for sym, pos in sorted(acct.positions.items()):
        px = prices.get(sym)
        entry, notes = _thesis(conn, sym)
        p = prot.get(sym)
        value = pos.qty * px if px else None
        L.append(f"### {sym}")
        L.append(f"- {pos.qty:g} акц., средняя ${_fmt(pos.avg_cost)}, сейчас ${_fmt(px)}"
                 + (f", результат {(px / pos.avg_cost - 1) * 100:+.2f}%" if px else "")
                 + (f", доля {value / equity * 100:.1f}% капитала" if value and equity else ""))
        if p:
            trail = conn.execute(
                "SELECT trail_pct, trail_after, high_water FROM orders WHERE symbol = ? AND role = 'STOP' AND status = 'WORKING'",
                (sym,),
            ).fetchone()
            line = f"- Стоп ${_fmt(p.stop)}, цель ${_fmt(p.target)}"
            if trail and trail["trail_pct"]:
                line += f", трейлинг {trail['trail_pct']}% (включение {_fmt(trail['trail_after'])}, максимум {_fmt(trail['high_water'])})"
            L.append(line)
        if pos.opened_ts:
            days = len(calendar.sessions_between(datetime.fromisoformat(pos.opened_ts).date(), session)) - 1
            L.append(f"- Открыта {pos.opened_ts[:10]}, торговых дней в позиции: {days}")
        if entry:
            L.append(f"- Горизонт: {entry.get('horizon_days')} дн., уверенность: {entry.get('conviction')}")
            L.append(f"- Тезис: {entry.get('thesis')}")
            L.append(f"- Катализатор: {entry.get('catalyst')}")
            L.append(f"- Тезис ошибочен, если: {entry.get('invalidation')}")
        for n in notes[-5:]:
            L.append(f"- {n['ts']} {n['action']}: {n['text']}")
        L.append("")

    entries = open_entries(conn, prices)
    if entries:
        L.append("## Неисполненные заявки на покупку")
        for e in entries:
            L.append(f"- {e.symbol}: {e.qty:g} акц. по ~${_fmt(e.reserve_price)}")
        L.append("")

    last_run = conn.execute("SELECT run_id FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
    if last_run:
        L.append(f"## Что стало с решениями прошлого запуска ({last_run['run_id']})")
        for r in conn.execute("SELECT symbol, action, status, reason FROM decisions WHERE run_id = ? ORDER BY id",
                              (last_run["run_id"],)):
            mark = "принято" if r["status"] == "APPROVED" else "ОТКЛОНЕНО"
            L.append(f"- {r['action']} {r['symbol']}: {mark} — {r['reason']}")
        L.append("")

    trades = closed_trades(conn)[-10:]
    if trades:
        L.append("## Последние закрытые сделки")
        L.append("| Акция | Открыта | Закрыта | Результат | Выход |")
        L.append("|---|---|---|---|---|")
        for t in reversed(trades):
            L.append(f"| {t.symbol} | {t.opened_ts[:10]} | {t.closed_ts[:10]} | {t.pnl:+.2f} ({t.pnl_pct:+.2f}%) | "
                     f"{', '.join(t.exit_roles)} |")
        L.append("")

    L.append("## Лимиты пользователя (действуют сейчас)")
    for row in describe(limits):
        L.append(f"- `{row['name']}` = {row['value']} — {row['label']}")
    L.append("")

    if playbook:
        L.append("## Плейбук (выводы из прошлых сделок)")
        L.append(playbook.strip())
        L.append("")
    return "\n".join(L)
