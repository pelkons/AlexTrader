"""The site: one user, Russian or English, server-rendered. Reads the journal; writes only limits, mode and cash."""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timezone
from urllib.parse import urlencode
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from pydantic import ValidationError

from .. import calendar, runtime
from ..audit import list_audits
from ..analyst import PLAYBOOK, RUNS, run_dir, run_id_for
from ..db import connect, iso, log_event, transaction, utcnow
from ..engine import BENCHMARKS, kill_all, peak_equity, protection
from ..limits import Limits, current_limits, current_mode, set_limits, set_mode
from ..portfolio import closed_trades, load_account
from ..settings import TZ, TZ_LABEL
from . import auth
from .i18n import COOKIE as LANG_COOKIE, LANGS, current as current_lang, set_lang, t

HERE = Path(__file__).parent
NY = ZoneInfo("America/New_York")

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")

ROLE_RU = {"ENTRY": "покупка", "STOP": "стоп", "TARGET": "цель", "EXIT": "продажа"}
ACTION_RU = {"BUY": "Покупка", "ADD": "Докупка", "SELL": "Продажа", "HOLD": "Держать"}
EVENT_RU = {
    "analyst_started": "Аналитик начал разбор", "analyst_finished": "Аналитик закончил разбор",
    "report_received": "Отчёт аналитика принят к исполнению", "report_invalid": "Отчёт аналитика с ошибкой формата",
    "report_skipped": "День пропущен", "decision": "Решение", "order_placed": "Ордер выставлен",
    "order_modified": "Ордер изменён", "order_cancelled": "Ордер отменён", "order_expired": "Ордер истёк",
    "order_rejected": "Ордер отклонён", "fill": "Исполнение", "protection_active": "Стоп и цель активны",
    "stop_trailed": "Трейлинг поднял стоп", "limits_changed": "Лимиты изменены", "mode_changed": "Режим изменён",
    "deposit": "Пополнение счёта", "withdrawal": "Вывод со счёта",
    "review_requested": "Запрошен внеплановый разбор", "news_checked": "Проверены новости",
    "news_material": "Важная новость по позиции", "evening_skipped": "Вечерний разбор не нужен",
}


# ---- helpers ------------------------------------------------------------------------------------

def money(x) -> str:
    if x is None:
        return "—"
    return f"${x:,.2f}".replace(",", " ")


def signed(x, suffix="") -> str:
    if x is None:
        return "—"
    return f"{x:+,.2f}{suffix}".replace(",", " ")


def tone(x) -> str:
    if x is None or abs(x) < 1e-9:
        return "flat"
    return "up" if x > 0 else "down"


def local_time(ts: str | None) -> str:
    if not ts:
        return "—"
    return datetime.fromisoformat(ts).astimezone(TZ).strftime("%d.%m %H:%M")


templates.env.filters.update(money=money, signed=signed, tone=tone, local_time=local_time,
                             md=lambda text: md.render(text or ""), action_ru=lambda a: t(ACTION_RU.get(a, a)),
                             role_ru=lambda r: t(ROLE_RU.get(r, r)), event_ru=lambda k: t(EVENT_RU.get(k, k)), t=t)
templates.env.globals["t"] = t

_quote_cache: dict[str, tuple[float, dict]] = {}


def live_prices(symbols: list[str]) -> dict[str, float]:
    key = ",".join(sorted(set(symbols)))
    hit = _quote_cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    quotes = runtime.market_data().quotes(sorted(set(symbols)), utcnow())
    prices = {s: q.price for s, q in quotes.items()}
    _quote_cache[key] = (time.time(), prices)
    return prices


def session_of(request: Request) -> dict | None:
    return auth.read_session(request.cookies.get(auth.COOKIE))


def page(request: Request, name: str, sess: dict, **ctx) -> HTMLResponse:
    conn = connect()
    mode, reason = current_mode(conn)
    ctx.update(request=request, csrf=auth.csrf_token(sess), mode=mode, mode_reason=reason,
               now_local=datetime.now(TZ).strftime("%d.%m.%Y %H:%M"), tz_label=TZ_LABEL, path=request.url.path,
               tick_stale=_tick_stale(), lang=current_lang(), langs=LANGS)
    return templates.TemplateResponse(request, name, ctx)


def _tick_stale() -> str | None:
    """A warning when the minute tick (guardian + schedule) has not completed for over 5 minutes."""
    hb = runtime.tick_heartbeat()
    if not hb.exists():
        return None
    age = datetime.now().timestamp() - hb.stat().st_mtime
    if age <= 5 * 60:
        return None
    last = datetime.fromtimestamp(hb.stat().st_mtime, TZ).strftime("%d.%m %H:%M")
    return t("Страж не отрабатывает с {last}: нет сверки с брокером, расписание стоит. Claude должен посмотреть.").format(last=last)


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _to_login(request: Request, exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


def require(request: Request) -> dict:
    sess = session_of(request)
    if sess is None:
        raise LoginRequired()
    return sess


def require_post(request: Request, token: str | None) -> dict:
    sess = require(request)
    if not auth.csrf_ok(sess, token):
        raise HTTPException(403, "CSRF")
    return sess


@app.middleware("http")
async def security_headers(request: Request, call_next):
    set_lang(request.cookies.get(LANG_COOKIE))
    resp: Response = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Vary"] = "Cookie"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"
    )
    if request.url.path not in ("/login",) and not request.url.path.startswith("/static"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ---- login --------------------------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, error: str = ""):
    return templates.TemplateResponse(request, "login.html", {"error": error, "lang": current_lang(), "langs": LANGS,
                                                              "path": "/login"})


@app.get("/lang/{code}")
def choose_language(code: str, next: str = "/"):
    """Remember the language in a cookie and go back; open to anyone (it changes only how the site reads)."""
    if code not in LANGS:
        raise HTTPException(404)
    target = next if next.startswith("/") and not next.startswith("//") and "\\" not in next else "/"
    resp = RedirectResponse(target, status_code=303)
    resp.set_cookie(LANG_COOKIE, code, max_age=365 * 86400, samesite="lax", secure=True)
    return resp


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    client = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    if auth.throttled(client):
        return RedirectResponse("/login?" + urlencode({"error": t("Слишком много попыток, подождите 15 минут")}), status_code=303)
    if not auth.check_password(password, client):
        return RedirectResponse("/login?" + urlencode({"error": t("Неверный пароль")}), status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, secure=True, samesite="strict")
    return resp


@app.post("/logout")
def logout(request: Request, csrf: str = Form(None)):
    require_post(request, csrf)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE)
    return resp


# ---- overview -----------------------------------------------------------------------------------

def _account_view(conn) -> dict:
    acct = load_account(conn)
    prices = live_prices(list(acct.positions) + list(BENCHMARKS))
    have_all = all(s in prices for s in acct.positions)
    equity = acct.equity(prices) if have_all else None
    peak = peak_equity(conn, acct.deposits)
    prot = protection(conn)
    trail = {r["symbol"]: r for r in conn.execute(
        "SELECT symbol, trail_pct, trail_after, high_water FROM orders WHERE role='STOP' AND status='WORKING'")}
    positions = []
    for sym, p in sorted(acct.positions.items()):
        px = prices.get(sym)
        value = p.qty * px if px else None
        pr = prot.get(sym)
        t = trail.get(sym)
        positions.append({
            "symbol": sym, "qty": p.qty, "avg_cost": p.avg_cost, "price": px, "value": value,
            "pnl": (px - p.avg_cost) * p.qty if px else None,
            "pnl_pct": (px / p.avg_cost - 1) * 100 if px else None,
            "weight": value / equity * 100 if value and equity else None,
            "stop": pr.stop if pr else None, "target": pr.target if pr else None,
            "stop_dist": (px - pr.stop) / px * 100 if pr and pr.stop and px else None,
            "trail_pct": t["trail_pct"] if t else None, "trail_after": t["trail_after"] if t else None,
            "opened": p.opened_ts,
        })
    prev_close = conn.execute("SELECT equity FROM equity_snapshots WHERE kind='close' ORDER BY id DESC LIMIT 1").fetchone()
    # each index from its first known price (an opening snapshot may have none yet)
    snaps = [json.loads(r["benchmarks"]) for r in conn.execute("SELECT benchmarks FROM equity_snapshots ORDER BY id")]
    b0 = {b: next((s[b] for s in snaps if s.get(b)), None) for b in BENCHMARKS}
    bench = {b: (prices[b] / b0[b] - 1) * 100 for b in BENCHMARKS if b0.get(b) and b in prices}
    return {
        "equity": equity, "cash": acct.cash, "deposits": acct.deposits, "realized": acct.realized,
        "invested": acct.market_value(prices) if have_all else None,
        "total_pct": (equity / acct.deposits - 1) * 100 if equity and acct.deposits else None,
        "total_usd": equity - acct.deposits if equity else None,
        "drawdown_pct": (equity / peak - 1) * 100 if equity and peak else None,
        "day_pct": (equity / prev_close["equity"] - 1) * 100 if equity and prev_close else None,
        "bench": bench, "positions": positions, "prices": prices,
    }


def _chart(conn, account: dict) -> dict:
    """Account, SPY and QQQ indexed to 100 at the first snapshot (one axis, common base)."""
    rows = conn.execute("SELECT ts, session, kind, equity, benchmarks FROM equity_snapshots ORDER BY id").fetchall()
    pts = [(r["ts"], r["equity"], json.loads(r["benchmarks"])) for r in rows]
    if account["equity"] is not None:
        pts.append((iso(utcnow()), account["equity"], {b: account["prices"].get(b) for b in BENCHMARKS}))
    if not pts:
        return {"points": []}
    e0 = pts[0][1]
    # each index is based on its first known price (an opening snapshot may have none yet)
    b0 = {k: next((b[k] for _, _, b in pts if b.get(k)), None) for k in BENCHMARKS}
    out = []
    for ts, eq, b in pts:
        out.append({
            "t": datetime.fromisoformat(ts).astimezone(TZ).strftime("%d.%m %H:%M"),
            "acct": round(eq / e0 * 100, 3),
            **{k.lower(): round(b[k] / b0[k] * 100, 3) for k in BENCHMARKS if b.get(k) and b0.get(k)},
        })
    return {"points": out}


def _today(conn) -> dict:
    now = utcnow()
    day = calendar.next_session(now.astimezone(NY).date())
    open_t, close_t = calendar.session_bounds(day)
    rid = run_id_for(day)
    kinds = {r["kind"]: r for r in conn.execute(
        "SELECT kind, ts, payload FROM events WHERE json_extract(payload,'$.run_id') = ? ORDER BY id", (rid,))}
    if "report_received" in kinds:
        status, detail = "исполнено", local_time(kinds["report_received"]["ts"])
    elif "report_skipped" in kinds:
        status, detail = "пропущено", json.loads(kinds["report_skipped"]["payload"]).get("reason", "")
    elif "analyst_finished" in kinds:
        wait = max(5, current_limits(conn).no_buys_after_open_min)
        status, detail = "разбор готов", f"исполнение через {wait} минут после открытия"
    elif "analyst_started" in kinds:
        status, detail = "идёт разбор", local_time(kinds["analyst_started"]["ts"])
    else:
        status, detail = "ждёт", "разбор начнётся за 90 минут до открытия"
    return {
        "session": day, "open": open_t.astimezone(TZ).strftime("%H:%M"), "close": close_t.astimezone(TZ).strftime("%H:%M"),
        "is_today": day == now.astimezone(TZ).date(), "status": status, "detail": detail,
        "has_analysis": (run_dir(day) / "analysis.md").exists(),
    }


@app.get("/", response_class=HTMLResponse)
def overview(request: Request):
    sess = require(request)
    conn = connect()
    account = _account_view(conn)
    return page(request, "overview.html", sess, a=account, chart=json.dumps(_chart(conn, account)),
                today=_today(conn), broker=_broker_status(conn))


def _broker_status(conn) -> dict:
    """Which broker executes, and whether the last reconciliation with it was clean."""
    name = runtime.config()["broker"]
    out = {"name": {"sim": "симулятор", "ibkr-paper": "IBKR, бумажный счёт"}.get(name, name), "ok": True, "note": ""}
    if name == "sim":
        return out
    last = {r["kind"]: r for r in conn.execute(
        "SELECT kind, ts, payload FROM events WHERE id IN (SELECT MAX(id) FROM events "
        "WHERE kind IN ('reconcile','broker_unreachable','broker_error') GROUP BY kind)")}
    rec = json.loads(last["reconcile"]["payload"]) if "reconcile" in last else None
    newest = max(last.values(), key=lambda r: r["ts"]) if last else None
    if rec:
        out["account"] = rec.get("account")
    if newest is None:
        out.update(ok=False, note="сверки ещё не было")
    elif newest["kind"] == "broker_unreachable":
        out.update(ok=False, note=f"шлюз недоступен с {_short_ts(newest['ts'])}")
    elif newest["kind"] == "broker_error":
        out.update(ok=False, note=f"ошибка брокера {_short_ts(newest['ts'])}: {json.loads(newest['payload']).get('error', '')}")
    elif not rec["positions_ok"]:
        out.update(ok=False, note="позиции расходятся со счётом: " + ", ".join(
            f"{s} журнал {d['journal']:g} / IBKR {d['ibkr']:g}" for s, d in rec["position_diffs"].items()))
    elif rec.get("cash_diff"):
        out.update(note=f"позиции совпадают; деньги отличаются на ${rec['cash_diff']:,.2f}")
    else:
        out.update(note="позиции и деньги совпадают со счётом")
    return out


def _short_ts(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone(TZ).strftime("%d.%m %H:%M")


@app.post("/mode")
def change_mode(request: Request, action: str = Form(...), csrf: str = Form(None), confirm: str = Form("")):
    require_post(request, csrf)
    conn = connect()
    now = utcnow()
    if action == "pause":
        set_mode(conn, "PAUSED", "пауза с сайта", now)
    elif action == "resume":
        set_mode(conn, "ACTIVE", "возобновлено с сайта", now)
    elif action == "kill":
        if confirm.strip().upper() not in ("ЗАКРЫТЬ", "CLOSE"):
            raise HTTPException(400, t("Для закрытия всех позиций введите слово ЗАКРЫТЬ"))
        data = runtime.market_data()
        broker = runtime.broker(conn, data)
        try:
            kill_all(conn, broker, "аварийная кнопка на сайте", now)
        finally:
            broker.close()
    else:
        raise HTTPException(400, "unknown action")
    return RedirectResponse("/", status_code=303)


# ---- analyst runs -------------------------------------------------------------------------------

KIND_RU = {"morning": "Утренний разбор", "intraday": "Внеплановый разбор", "evening": "Вечерний разбор"}


def _run_meta(conn, session: str, sub: str | None, d: Path) -> dict:
    rid = f"{session}-{sub}" if sub else f"{session}-morning"
    kind = "morning" if not sub else ("evening" if sub == "evening" else "intraday")
    dec = conn.execute("SELECT status FROM decisions WHERE run_id = ?", (rid,)).fetchall()
    view = None
    for name, key in (("report.json", "market_view"), ("evening.json", "summary")):
        if (d / name).exists():
            try:
                view = json.loads((d / name).read_text()).get(key)
            except json.JSONDecodeError:
                pass
    started = conn.execute("SELECT ts FROM events WHERE kind = 'analyst_started' AND json_extract(payload,'$.run_id') = ?",
                           (rid,)).fetchone()
    skipped = conn.execute("SELECT payload FROM events WHERE kind = 'report_skipped' AND json_extract(payload,'$.run_id') = ?",
                           (rid,)).fetchone()
    trigger = None
    if kind == "intraday":
        req = conn.execute("SELECT payload FROM events WHERE kind = 'review_requested' AND json_extract(payload,'$.run_id') = ?",
                           (rid,)).fetchone()
        if req:
            trigger = "; ".join(f"{t['symbol']}: {t['detail']}" for t in json.loads(req["payload"])["triggers"])
    return {"session": session, "sub": sub, "run_id": rid, "kind": kind, "kind_ru": KIND_RU[kind],
            "url": f"/runs/{session}" + (f"/{sub}" if sub else ""), "started": started["ts"] if started else None,
            "has_analysis": (d / "analysis.md").exists(), "summary": view, "trigger": trigger,
            "approved": sum(1 for r in dec if r["status"] == "APPROVED"),
            "rejected": sum(1 for r in dec if r["status"] == "REJECTED"), "executed": bool(dec),
            "skipped": json.loads(skipped["payload"]).get("reason") if skipped else None}


def _runs() -> list[dict]:
    if not RUNS.exists():
        return []
    conn = connect()
    out = []
    for d in sorted(RUNS.iterdir(), reverse=True):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name):
            continue
        day = []
        if (d / "report.json").exists() or (d / "analysis.md").exists():
            day.append(_run_meta(conn, d.name, None, d))
        for sub in sorted(x for x in d.iterdir() if x.is_dir() and re.fullmatch(r"intraday-\d{4}|evening", x.name)):
            day.append(_run_meta(conn, d.name, sub.name, sub))
        order = {"evening": 0, "intraday": 1, "morning": 2}
        out.extend(sorted(day, key=lambda r: (order[r["kind"]], -(int(r["sub"][-4:]) if r["kind"] == "intraday" else 0))))
    return out


@app.get("/runs", response_class=HTMLResponse)
def runs(request: Request):
    sess = require(request)
    return page(request, "runs.html", sess, runs=_runs())


@app.get("/runs/{session}", response_class=HTMLResponse)
@app.get("/runs/{session}/{sub}", response_class=HTMLResponse)
def run_view(request: Request, session: str, sub: str | None = None):
    sess = require(request)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", session) or (sub and not re.fullmatch(r"intraday-\d{4}|evening", sub)):
        raise HTTPException(404)
    d = RUNS / session / (sub or "")
    if not d.exists():
        raise HTTPException(404)
    conn = connect()
    meta = _run_meta(conn, session, sub, d)
    analysis = (d / "analysis.md").read_text() if (d / "analysis.md").exists() else None
    decisions = [dict(r) | {"body": json.loads(r["body"])} for r in conn.execute(
        "SELECT * FROM decisions WHERE run_id = ? ORDER BY id", (meta["run_id"],))]
    reviews = [dict(r) | {"body": json.loads(r["body"])} for r in conn.execute(
        "SELECT * FROM trade_reviews WHERE run_id = ? ORDER BY id", (meta["run_id"],))]
    if (d / "claude_output.json").exists():
        try:
            m = json.loads((d / "claude_output.json").read_text())
            meta.update(turns=m.get("num_turns"), minutes=round((m.get("duration_ms") or 0) / 60000, 1))
        except json.JSONDecodeError:
            pass
    return page(request, "run.html", sess, session=session, analysis=analysis, decisions=decisions,
                reviews=reviews, meta=meta, has_report=(d / "report.json").exists())


# ---- playbook -----------------------------------------------------------------------------------

@app.get("/playbook", response_class=HTMLResponse)
def playbook(request: Request):
    sess = require(request)
    conn = connect()
    current = PLAYBOOK.read_text() if PLAYBOOK.exists() else None
    hist_dir = PLAYBOOK.parent / "playbook_history"
    history = sorted((p.stem for p in hist_dir.glob("*.md")), reverse=True) if hist_dir.exists() else []
    reviews = [dict(r) | {"body": json.loads(r["body"])} for r in conn.execute(
        "SELECT * FROM trade_reviews ORDER BY id DESC")]
    return page(request, "playbook.html", sess, current=current, history=history, reviews=reviews)


@app.get("/playbook/{version}", response_class=HTMLResponse)
def playbook_version(request: Request, version: str):
    sess = require(request)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
        raise HTTPException(404)
    f = PLAYBOOK.parent / "playbook_history" / f"{version}.md"
    if not f.exists():
        raise HTTPException(404)
    return page(request, "playbook.html", sess, current=f.read_text(), version=version, history=[], reviews=[])


# ---- trades -------------------------------------------------------------------------------------

@app.get("/trades", response_class=HTMLResponse)
def trades(request: Request):
    sess = require(request)
    conn = connect()
    reviews = {(r["symbol"], r["closed_ts"]): json.loads(r["body"]) for r in conn.execute("SELECT * FROM trade_reviews")}
    closed = [{"t": t, "review": reviews.get((t.symbol, t.closed_ts))} for t in reversed(closed_trades(conn))]
    decisions = [dict(r) | {"body": json.loads(r["body"])} for r in conn.execute(
        "SELECT * FROM decisions WHERE action != 'HOLD' ORDER BY id DESC LIMIT 200")]
    return page(request, "trades.html", sess, closed=closed, decisions=decisions)


@app.get("/stock/{symbol}", response_class=HTMLResponse)
def stock(request: Request, symbol: str):
    sess = require(request)
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", symbol):
        raise HTTPException(404)
    conn = connect()
    decisions = [dict(r) | {"body": json.loads(r["body"])} for r in conn.execute(
        "SELECT * FROM decisions WHERE symbol = ? ORDER BY id DESC", (symbol,))]
    fills = conn.execute(
        "SELECT f.*, o.role FROM fills f JOIN orders o ON o.id = f.order_id WHERE f.symbol = ? ORDER BY f.id DESC",
        (symbol,)).fetchall()
    stop_moves = [json.loads(r["payload"]) | {"ts": r["ts"]} for r in conn.execute(
        "SELECT ts, payload FROM events WHERE kind = 'stop_trailed' AND json_extract(payload,'$.symbol') = ? ORDER BY id DESC LIMIT 30",
        (symbol,))]
    account = _account_view(conn)
    position = next((p for p in account["positions"] if p["symbol"] == symbol), None)
    if not decisions and not fills:
        raise HTTPException(404)
    reviews = [dict(r) | {"body": json.loads(r["body"])} for r in conn.execute(
        "SELECT * FROM trade_reviews WHERE symbol = ? ORDER BY id DESC", (symbol,))]
    return page(request, "stock.html", sess, symbol=symbol, decisions=decisions, fills=fills,
                stop_moves=stop_moves, position=position, reviews=reviews)


# ---- limits and cash ----------------------------------------------------------------------------

LIMIT_GROUPS = [
    ("Риск на сделку", ["risk_per_trade_pct", "conviction_risk_multipliers", "max_stop_distance_pct"]),
    ("Размер портфеля", ["position_weights", "max_position_pct", "max_positions", "max_sector_pct",
                         "min_order_value", "max_free_cash"]),
    ("Защита счёта", ["daily_loss_stop_pct", "drawdown_pause_pct", "drawdown_kill_pct"]),
    ("Какие акции можно", ["min_price", "min_avg_dollar_volume", "earnings_blackout_days"]),
    ("Время", ["no_buys_after_open_min"]),
    ("Разрешения", ["allow_fractional", "allow_average_down"]),
    ("Внеплановые разборы", ["review_move_pct", "max_intraday_reviews", "news_reviews"]),
]
assert {n for _, names in LIMIT_GROUPS for n in names} == set(Limits.model_fields), "every limit must be on the form"


@app.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request):
    sess = require(request)
    return page(request, "audit.html", sess, audits=list_audits())


@app.get("/limits", response_class=HTMLResponse)
def limits_page(request: Request, error: str = "", saved: str = ""):
    sess = require(request)
    conn = connect()
    lim = current_limits(conn)
    fields = Limits.model_fields
    groups = [(title, [{"name": n, "label": fields[n].description, "value": getattr(lim, n),
                        "kind": "bool" if isinstance(getattr(lim, n), bool) else
                        "dict" if isinstance(getattr(lim, n), dict) else
                        "int" if isinstance(getattr(lim, n), int) else "float"} for n in names])
              for title, names in LIMIT_GROUPS]
    history = [dict(r) | {"limits": json.loads(r["limits"])} for r in conn.execute(
        "SELECT * FROM limits_history ORDER BY id DESC LIMIT 30")]
    for i, h in enumerate(history):
        prev = history[i + 1]["limits"] if i + 1 < len(history) else {}
        h["changes"] = [(k, prev.get(k), v) for k, v in h["limits"].items() if prev and prev.get(k) != v]
    acct = load_account(conn)
    flows = conn.execute("SELECT * FROM cash_flows ORDER BY id DESC").fetchall()
    return page(request, "limits.html", sess, groups=groups, history=history, error=error, saved=saved,
                cash=acct.cash, flows=flows)


@app.post("/limits")
async def limits_save(request: Request):
    form = await request.form()
    require_post(request, form.get("csrf"))
    conn = connect()
    current = current_limits(conn).model_dump()
    new: dict = {}
    for name, value in current.items():
        if isinstance(value, bool):
            new[name] = form.get(name) == "on"
        elif isinstance(value, dict):
            new[name] = {k: float(form.get(f"{name}.{k}", v)) for k, v in value.items()}
        elif isinstance(value, int):
            new[name] = int(float(form.get(name, value)))
        else:
            new[name] = float(str(form.get(name, value)).replace(",", "."))
    try:
        limits = Limits.model_validate(new)
    except ValidationError as exc:
        msg = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        return RedirectResponse("/limits?" + urlencode({"error": msg}), status_code=303)
    if limits.model_dump() == current:
        return RedirectResponse("/limits?" + urlencode({"saved": t("Изменений нет")}), status_code=303)
    set_limits(conn, limits, "пользователь (сайт)", str(form.get("comment", ""))[:500])
    return RedirectResponse("/limits?" + urlencode({"saved": t("Лимиты сохранены")}), status_code=303)


@app.post("/cash")
def cash_flow(request: Request, csrf: str = Form(None), amount: float = Form(...), note: str = Form("")):
    require_post(request, csrf)
    conn = connect()
    if amount == 0:
        return RedirectResponse("/limits", status_code=303)
    if amount < 0 and -amount > load_account(conn).cash + 1e-6:
        return RedirectResponse("/limits?" + urlencode({"error": t("Нельзя вывести больше свободных денег")}), status_code=303)
    now = utcnow()
    with transaction(conn):
        conn.execute("INSERT INTO cash_flows (ts, amount, note) VALUES (?, ?, ?)",
                     (iso(now), amount, note[:200] or ("пополнение с сайта" if amount > 0 else "вывод с сайта")))
        log_event(conn, "deposit" if amount > 0 else "withdrawal", {"amount": amount, "note": note[:200]}, now)
    return RedirectResponse("/limits?" + urlencode({"saved": t("Счёт обновлён")}), status_code=303)


# ---- broker -------------------------------------------------------------------------------------

@app.get("/broker", response_class=HTMLResponse)
def broker_page(request: Request, error: str = "", saved: str = ""):
    sess = require(request)
    conn = connect()
    cred = runtime.ibkr_credentials()
    if cred["updated"]:
        cred["updated"] = datetime.fromtimestamp(cred["updated"], TZ).strftime("%d.%m.%Y %H:%M")
    return page(request, "broker.html", sess, broker=_broker_status(conn), cred=cred, error=error, saved=saved)


@app.post("/broker/credentials")
def broker_credentials(request: Request, csrf: str = Form(None), user: str = Form(""), password: str = Form("")):
    require_post(request, csrf)
    try:
        runtime.save_ibkr_credentials(user, password or None)
    except ValueError as exc:
        return RedirectResponse("/broker?" + urlencode({"error": str(exc)}), status_code=303)
    conn = connect()
    with transaction(conn):
        log_event(conn, "ibkr_credentials_saved", {"user": user.strip(), "password_changed": bool(password)})
    return RedirectResponse("/broker?" + urlencode({"saved": t("Сохранено на сервере")}), status_code=303)


# ---- journal ------------------------------------------------------------------------------------

@app.get("/journal", response_class=HTMLResponse)
def journal(request: Request):
    sess = require(request)
    conn = connect()
    events = [dict(r) | {"payload": json.loads(r["payload"])} for r in conn.execute(
        "SELECT * FROM events ORDER BY id DESC LIMIT 300")]
    return page(request, "journal.html", sess, events=events)


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


@app.get("/healthz")
def healthz():
    return {"ok": True, "ts": datetime.now(timezone.utc).isoformat()}
