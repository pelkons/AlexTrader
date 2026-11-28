"""Weekly independent audit of the analyst.

A separate Claude run that sees only facts (decisions, fills, prices, a scorecard computed by code) and
judges the quality of the analyst's work, not just its luck. Its report goes to the user (site page "Аудит")
and, as a short advisory note, to the analyst's next runs. It cannot trade, change limits or touch the playbook.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .db import connect, iso, log_event, transaction, utcnow
from .engine import BENCHMARKS
from .marketdata import MarketData
from .portfolio import closed_trades, load_account

ROOT = Path(__file__).resolve().parents[2]
AUDITS = Path(os.environ.get("TRADER_AUDITS", ROOT / "var" / "audits"))
MIN_CLOSED_FOR_CONCLUSIONS = 20  # below this the auditor must say that the sample is too small


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["ошибка процесса", "закономерность", "сильная сторона", "гипотеза", "что было бы, если"]
    pattern: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+){0,4}$",
                         description="Stable slug of the behaviour, e.g. stop-too-tight; the same slug in later audits "
                                     "lets the code see that it repeats")
    title: str = Field(min_length=5, max_length=120)
    evidence: str = Field(min_length=30, description="Concrete trades, dates and numbers behind the finding")
    recommendation: str = Field(min_length=10, description="What the analyst should do differently, or keep doing")
    confidence: Literal["высокая", "средняя", "низкая"]


class AuditReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    verdict: Literal["хорошо", "нормально", "слабо", "мало данных"]
    sample_note: str = Field(min_length=20, description="How much data there is and what it can and cannot prove")
    findings: list[Finding] = Field(max_length=8)
    playbook_check: str = Field(min_length=10, description="Which playbook rules the facts support, contradict or leave open")
    previous_followup: str = Field(min_length=10, description="Were last audit's recommendations followed, and did it help")
    for_analyst: list[str] = Field(max_length=5, description="Short advisory notes for the analyst, each with its evidence")
    summary: str = Field(min_length=40, description="Short summary for the user, in Russian")


# ---- what-if numbers: what the price did while the trade was open and after it ended ----------------

def _what_if(conn: sqlite3.Connection, data: MarketData, t, spy) -> str | None:
    bars = data.daily_bars(t.symbol, 150)
    buy = conn.execute("SELECT price FROM fills WHERE symbol = ? AND side = 'BUY' AND ts >= ? ORDER BY id LIMIT 1",
                       (t.symbol, t.opened_ts)).fetchone()
    sell = conn.execute("SELECT price FROM fills WHERE symbol = ? AND side = 'SELL' AND ts <= ? ORDER BY id DESC LIMIT 1",
                        (t.symbol, t.closed_ts)).fetchone()
    if bars is None or bars.empty or not buy or not sell:
        return None
    day = lambda ts: datetime.fromisoformat(ts).date()
    dates = [d.date() for d in bars.index]
    inside = bars[[day(t.opened_ts) <= d <= day(t.closed_ts) for d in dates]]
    after = bars[[d > day(t.closed_ts) for d in dates]]
    entry, exit_px = buy["price"], sell["price"]
    parts = []
    if not inside.empty:
        parts.append(f"пока была открыта: максимум {(inside['High'].max() / entry - 1) * 100:+.1f}%, "
                     f"минимум {(inside['Low'].min() / entry - 1) * 100:+.1f}% от входа")
    if not after.empty:
        head = after.head(10)
        parts.append(f"после выхода за {len(head)} дн.: максимум {(head['High'].max() / exit_px - 1) * 100:+.1f}%, "
                     f"минимум {(head['Low'].min() / exit_px - 1) * 100:+.1f}% от цены выхода")
        parts.append(f"если бы держали до сегодня: {(after['Close'].iloc[-1] / entry - 1) * 100:+.1f}% вместо {t.pnl_pct:+.1f}%")
    if spy is not None and not spy.empty:
        window = spy[[day(t.opened_ts) <= d.date() <= day(t.closed_ts) for d in spy.index]]
        if len(window) > 1:
            parts.append(f"SPY за то же время {(window['Close'].iloc[-1] / window['Close'].iloc[0] - 1) * 100:+.1f}%")
    return "; ".join(parts) or None


# ---- scorecard: numbers computed by code, so the auditor does not have to trust anyone's arithmetic ----

def _days(a: str, b: str) -> float:
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 86400


def build_scorecard(conn: sqlite3.Connection, data: MarketData, now: datetime) -> str:
    acct = load_account(conn)
    trades = closed_trades(conn)
    held = sorted(acct.positions)
    sold = sorted({t.symbol for t in trades})
    quotes = data.quotes(sorted(set(held) | set(sold) | set(BENCHMARKS)), now)
    prices = {s: q.price for s, q in quotes.items()}

    L = ["# Сводка (посчитана кодом)", ""]
    first = conn.execute("SELECT ts, session, benchmarks FROM equity_snapshots ORDER BY id LIMIT 1").fetchone()
    sessions = conn.execute("SELECT COUNT(DISTINCT session) FROM equity_snapshots").fetchone()[0]
    L.append(f"Торговых сессий в истории: {sessions}. Первая запись: {first['session'] if first else '—'}.")
    have_all = all(s in prices for s in acct.positions)
    if have_all and acct.deposits:
        equity = acct.equity(prices)
        L.append(f"Капитал ${equity:,.2f} при внесённых ${acct.deposits:,.2f}: {(equity / acct.deposits - 1) * 100:+.2f}% с начала. "
                 f"Реализовано ${acct.realized:+,.2f}.")
    if first:
        b0 = json.loads(first["benchmarks"])
        bench = [f"{b} {(prices[b] / b0[b] - 1) * 100:+.2f}%" for b in BENCHMARKS if b0.get(b) and b in prices]
        if bench:
            L.append("Индексы за тот же период: " + ", ".join(bench) + ".")

    L += ["", "## Закрытые сделки", ""]
    if trades:
        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl <= 0]
        avg_w = sum(t.pnl_pct for t in wins) / len(wins) if wins else 0.0
        avg_l = sum(t.pnl_pct for t in losses) / len(losses) if losses else 0.0
        expectancy = sum(t.pnl_pct for t in trades) / len(trades)
        L.append(f"Всего {len(trades)}, прибыльных {len(wins)} ({len(wins) / len(trades) * 100:.0f}%). "
                 f"Средняя прибыльная {avg_w:+.2f}%, средняя убыточная {avg_l:+.2f}%, "
                 f"среднее на сделку {expectancy:+.2f}%, итог ${sum(t.pnl for t in trades):+,.2f}.")
        L.append(f"Выходы: {dict(Counter(r for t in trades for r in t.exit_roles))}. "
                 f"Среднее время в позиции {sum(_days(t.opened_ts, t.closed_ts) for t in trades) / len(trades):.1f} дн.")
        L.append("")
        for t in trades:
            exit_px = conn.execute(
                "SELECT f.price FROM fills f WHERE f.symbol = ? AND f.side = 'SELL' AND f.ts <= ? ORDER BY f.id DESC LIMIT 1",
                (t.symbol, t.closed_ts)).fetchone()
            since = (f"; с выхода цена {prices[t.symbol] / exit_px['price'] * 100 - 100:+.1f}%"
                     if exit_px and t.symbol in prices else "")
            L.append(f"- {t.symbol}: {t.pnl:+.2f}$ ({t.pnl_pct:+.2f}%), {_days(t.opened_ts, t.closed_ts):.1f} дн., "
                     f"выход {', '.join(t.exit_roles)}{since}")
    else:
        L.append("Закрытых сделок нет.")

    L += ["", "## Что было бы, если бы (по дневным барам)", ""]
    try:
        spy = data.daily_bars("SPY", 150)
    except Exception:
        spy = None
    wrote = False
    for t in trades:
        try:
            line = _what_if(conn, data, t, spy)
        except Exception as exc:  # one flaky symbol must not sink the whole scorecard
            line = f"нет данных ({exc.__class__.__name__})"
        if line:
            L.append(f"- {t.symbol}: {line}")
            wrote = True
    if not wrote:
        L.append("Данных по барам нет.")

    L += ["", "## Открытые позиции", ""]
    if acct.positions:
        sectors: Counter = Counter()
        for sym, p in sorted(acct.positions.items()):
            buy = conn.execute(
                "SELECT body FROM decisions WHERE symbol = ? AND action = 'BUY' AND status = 'APPROVED' ORDER BY id DESC LIMIT 1",
                (sym,)).fetchone()
            body = json.loads(buy["body"]) if buy else {}
            sector = body.get("resolved_sector") or "?"
            value = p.qty * prices[sym] if sym in prices else 0.0
            sectors[sector] += value
            pnl = (prices[sym] / p.avg_cost - 1) * 100 if sym in prices else None
            L.append(f"- {sym}: {p.qty:g} шт., средняя {p.avg_cost:.2f}, "
                     f"{'нет цены' if pnl is None else f'результат {pnl:+.1f}%'}, сектор {sector}, "
                     f"в позиции {_days(p.opened_ts, iso(now)):.1f} дн.")
        total = sum(sectors.values()) or 1.0
        L.append("Секторы по стоимости: " + ", ".join(f"{k} {v / total * 100:.0f}%" for k, v in sectors.most_common()) + ".")
    else:
        L.append("Позиций нет.")

    L += ["", "## Решения аналитика", ""]
    rows = conn.execute("SELECT action, status, reason FROM decisions").fetchall()
    by_action = Counter((r["action"], r["status"]) for r in rows)
    L.append("По действиям: " + (", ".join(f"{a} {s}: {n}" for (a, s), n in sorted(by_action.items())) or "решений нет") + ".")
    rejected = Counter(r["reason"] for r in rows if r["status"] == "REJECTED")
    if rejected:
        L.append("Чаще всего отклонял риск-движок: " + "; ".join(f"{k} ×{n}" for k, n in rejected.most_common(5)) + ".")
    return "\n".join(L)


# ---- storage -------------------------------------------------------------------------------------

def _past_patterns(before: str) -> list[set[str]]:
    """Patterns of earlier audits (newest first), to see which behaviours repeat from week to week."""
    out = []
    for p in sorted(AUDITS.glob("*.json"), reverse=True) if AUDITS.exists() else []:
        if p.stem >= before:
            continue
        try:
            out.append({f.pattern for f in AuditReport.model_validate_json(p.read_text()).findings
                        if f.kind != "сильная сторона"})
        except ValueError:
            continue
    return out


def streaks(rep: AuditReport, session: str) -> dict[str, int]:
    """How many audits in a row (this one included) flagged the same pattern."""
    past = _past_patterns(session)
    out = {}
    for f in rep.findings:
        if f.kind == "сильная сторона":
            continue
        n = 1
        for earlier in past:
            if f.pattern not in earlier:
                break
            n += 1
        out[f.pattern] = n
    return out


def render_for_analyst(rep: AuditReport, session: str) -> str:
    """The short advisory version the analyst reads: findings with confidence and its own action list."""
    lines = [f"# Замечания независимого аудитора (неделя до {session}, оценка: {rep.verdict})", "",
             "Это совет, а не приказ: он не отменяет лимиты и правила, и ты сам решаешь, что принять. "
             "Принимай то, что подтверждается фактами, и помни про малую выборку.", "",
             f"Выборка: {rep.sample_note}", ""]
    repeats = streaks(rep, session)
    for f in rep.findings:
        lines.append(f"- **{f.title}** [{f.kind}, уверенность: {f.confidence}]. {f.evidence} → {f.recommendation}")
        if repeats.get(f.pattern, 1) >= 2:
            lines.append(f"  - **Повторяется {repeats[f.pattern]} недели подряд** (`{f.pattern}`). Сам реши: либо меняешь тактику "
                         f"и записываешь это в плейбук, либо объясняешь с фактами, почему оставляешь как есть.")
    if rep.for_analyst:
        lines += ["", "Что сделать:"] + [f"- {x}" for x in rep.for_analyst]
    return "\n".join(lines) + "\n"


def save(rep: AuditReport, session: date, text: str) -> None:
    AUDITS.mkdir(parents=True, exist_ok=True)
    (AUDITS / f"{session.isoformat()}.md").write_text(text)
    (AUDITS / f"{session.isoformat()}.json").write_text(rep.model_dump_json(indent=2))
    (AUDITS / "latest_for_analyst.md").write_text(render_for_analyst(rep, session.isoformat()))


def latest_for_analyst() -> str | None:
    p = AUDITS / "latest_for_analyst.md"
    return p.read_text() if p.exists() else None


def list_audits() -> list[dict]:
    """Saved audits, newest first, for the site."""
    out = []
    for p in sorted(AUDITS.glob("*.json"), reverse=True) if AUDITS.exists() else []:
        try:
            rep = AuditReport.model_validate_json(p.read_text())
        except ValueError:
            continue
        md = p.with_suffix(".md")
        out.append({"session": p.stem, "report": rep, "text": md.read_text() if md.exists() else ""})
    return out
