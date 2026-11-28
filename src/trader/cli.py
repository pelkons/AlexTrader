"""Command line for operating the system: `trader <command>`."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from . import runtime
from .db import DEFAULT_DB, connect, iso, log_event, transaction, utcnow
from .engine import apply_report, kill_all, preview_report
from .limits import Limits, current_limits, current_mode, describe, set_limits, set_mode
from .marketdata import YahooData
from .portfolio import load_account

NY = ZoneInfo("America/New_York")


def _conn(args):
    return connect(args.db)


def cmd_init(args) -> int:
    conn = _conn(args)
    if conn.execute("SELECT COUNT(*) FROM cash_flows").fetchone()[0]:
        print("already initialized", file=sys.stderr)
        return 1
    now = utcnow()
    with transaction(conn):
        conn.execute("INSERT INTO cash_flows (ts, amount, note) VALUES (?, ?, ?)", (iso(now), args.capital, "начальный капитал"))
        log_event(conn, "deposit", {"amount": args.capital}, now)
    set_limits(conn, Limits(), "system", "стартовые лимиты")
    set_mode(conn, "ACTIVE", "инициализация")
    print(f"initialized with ${args.capital:,.2f}")
    return 0


def cmd_status(args) -> int:
    conn = _conn(args)
    acct = load_account(conn)
    mode, reason = current_mode(conn)
    data = YahooData()
    quotes = data.quotes(list(acct.positions), utcnow()) if acct.positions else {}
    prices = {s: q.price for s, q in quotes.items()}
    out = {
        "mode": mode, "mode_reason": reason, "cash": round(acct.cash, 2), "deposits": acct.deposits,
        "realized": round(acct.realized, 2),
        "positions": {s: {"qty": p.qty, "avg_cost": round(p.avg_cost, 4), "price": prices.get(s)} for s, p in acct.positions.items()},
    }
    if all(s in prices for s in acct.positions):
        out["equity"] = round(acct.equity(prices), 2)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_apply(args) -> int:
    conn = _conn(args)
    data = YahooData()
    raw = Path(args.report).read_text()
    broker = runtime.broker(conn, data)
    try:
        verdicts = apply_report(conn, broker, data, raw, utcnow())
    finally:
        broker.close()
    for v in verdicts:
        mark = "OK " if v.approved else "NO "
        print(f"{mark}{v.decision.action:4} {v.decision.symbol:6} {v.reason}")
    return 0


def cmd_tick(args) -> int:
    from .scheduler import start_unit, tick

    conn = _conn(args)
    data = YahooData()
    broker = runtime.broker(conn, data)
    try:
        result = tick(conn, broker, data, utcnow(), start_news=lambda: start_unit("trader-news.service"))
    finally:
        broker.close()
    runtime.tick_heartbeat().touch()
    print(json.dumps(result, default=str, ensure_ascii=False))
    return 0


def cmd_check(args) -> int:
    """Validate an analyst report and show what the risk engine would do right now. Writes nothing."""
    raw = Path(args.report).read_text()
    try:
        verdicts, state = preview_report(_conn(args), YahooData(), raw, utcnow())
    except Exception as exc:
        print(f"ОШИБКА ФОРМАТА:\n{exc}")
        return 1
    if state.get("buy_block"):
        print(f"Покупки сейчас заблокированы: {state['buy_block']}")
    for v in verdicts:
        mark = "ПРИНЯТО   " if v.approved else "ОТКЛОНЕНО "
        notes = f" [{'; '.join(v.notes)}]" if v.notes else ""
        print(f"{mark}{v.decision.action:4} {v.decision.symbol:6} {v.reason}{notes}")
    print("Формат верный. Цены в проверке — текущие; при исполнении размеры пересчитаются по живым ценам.")
    return 0


def cmd_research(args) -> int:
    from . import research

    if args.what == "market":
        out = research.market()
    elif args.what == "stock":
        if not args.args:
            print("укажите тикеры", file=sys.stderr)
            return 2
        out = research.stock(args.args)
    else:
        out = research.screen(args.args[0] if args.args else "most_actives")
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    return 0


def cmd_analyst(args) -> int:
    from . import calendar
    from .analyst import prepare, run, run_audit, run_evening, run_intraday

    now = utcnow()
    today = now.astimezone(NY).date()
    if args.kind == "intraday":
        result = run_intraday(now)
    elif args.kind == "invest":
        from .analyst import run_invest

        result = run_invest(now)
    elif args.kind == "audit":
        result = run_audit(date.fromisoformat(args.session) if args.session else today, now)
    elif args.kind == "evening":
        session = date.fromisoformat(args.session) if args.session else today
        result = run_evening(session, now)
    else:
        session = date.fromisoformat(args.session) if args.session else calendar.next_session(today)
        if args.prepare_only:
            print(prepare(session, now))
            return 0
        result = run(session, now)
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0 if result.get("report_valid") or result.get("skipped") else 1


def cmd_news_check(args) -> int:
    from .news import check_positions

    print(json.dumps(check_positions(_conn(args), utcnow()), ensure_ascii=False, indent=1, default=str))
    return 0


def cmd_limits(args) -> int:
    conn = _conn(args)
    if args.set:
        current = current_limits(conn).model_dump()
        for item in args.set:
            key, _, value = item.partition("=")
            if key not in current:
                print(f"unknown limit {key}", file=sys.stderr)
                return 2
            current[key] = json.loads(value)
        set_limits(conn, Limits.model_validate(current), args.author, args.comment)
    for row in describe(current_limits(conn)):
        print(f"{row['name']:28} {str(row['value']):>20}  {row['label']}")
    return 0


def cmd_mode(args) -> int:
    conn = _conn(args)
    if args.mode == "KILL":
        data = YahooData()
        broker = runtime.broker(conn, data)
        try:
            kill_all(conn, broker, args.reason, utcnow())
        finally:
            broker.close()
    else:
        set_mode(conn, args.mode, args.reason)
    print(current_mode(conn))
    return 0


def cmd_broker(args) -> int:
    if args.name:
        runtime.set_broker(args.name)
    print(json.dumps(runtime.config(), indent=1))
    return 0


def cmd_ibkr_check(args) -> int:
    """Connect to the gateway and show what IBKR sees, next to the journal. Places nothing."""
    from .broker.ibkr import BrokerUnavailable

    cfg = dict(runtime.config(), broker="ibkr-paper")
    try:
        gw = runtime.ibkr_gateway(cfg)
    except BrokerUnavailable as exc:
        print(f"НЕТ ПОДКЛЮЧЕНИЯ: {exc}")
        return 1
    try:
        acct = load_account(_conn(args))
        out = {
            "account": gw.account, "cash_ibkr": gw.cash(), "cash_journal": round(acct.cash, 2),
            "positions_ibkr": gw.positions(), "positions_journal": {s: p.qty for s, p in acct.positions.items()},
            "orders_ibkr": {k: v.status for k, v in gw.orders().items()},
            "executions_today": len(gw.executions()),
        }
    finally:
        gw.close()
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    return 0


def cmd_web_password(args) -> int:
    import getpass
    import secrets

    from .web import auth

    if args.generate:
        password = "-".join(secrets.token_urlsafe(6) for _ in range(3))
    else:
        password = getpass.getpass("Новый пароль сайта: ")
    auth.set_password(password)
    print(f"Пароль сайта установлен{': ' + password if args.generate else ''}. Все старые входы сброшены.")
    return 0


def cmd_web(args) -> int:
    import uvicorn

    uvicorn.run("trader.web.app:app", host=args.host, port=args.port, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="trader")
    p.add_argument("--db", default=str(DEFAULT_DB))
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create the account")
    s.add_argument("--capital", type=float, default=10_000.0)
    s.set_defaults(fn=cmd_init)

    sub.add_parser("status", help="account summary").set_defaults(fn=cmd_status)

    s = sub.add_parser("apply", help="apply an analyst report JSON")
    s.add_argument("report")
    s.set_defaults(fn=cmd_apply)

    sub.add_parser("tick", help="scheduler + guardian pass (run every minute)").set_defaults(fn=cmd_tick)

    s = sub.add_parser("check", help="validate an analyst report and preview risk verdicts")
    s.add_argument("report")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("research", help="read-only market facts for the analyst")
    s.add_argument("what", choices=["market", "stock", "screen"])
    s.add_argument("args", nargs="*")
    s.set_defaults(fn=cmd_research)

    s = sub.add_parser("analyst", help="run an analyst session now")
    s.add_argument("--kind", choices=["morning", "intraday", "evening", "invest", "audit"], default="morning")
    s.add_argument("--session", help="YYYY-MM-DD, default: next session (morning) / today (evening)")
    s.add_argument("--prepare-only", action="store_true")
    s.set_defaults(fn=cmd_analyst)

    s = sub.add_parser("limits", help="show or change limits")
    s.add_argument("--set", nargs="*", metavar="NAME=JSON")
    s.add_argument("--author", default="user")
    s.add_argument("--comment", default="")
    s.set_defaults(fn=cmd_limits)

    s = sub.add_parser("mode", help="ACTIVE / PAUSED / KILL (closes everything)")
    s.add_argument("mode", choices=["ACTIVE", "PAUSED", "KILL"])
    s.add_argument("--reason", default="вручную")
    s.set_defaults(fn=cmd_mode)

    sub.add_parser("news-check", help="fetch and judge news for held stocks").set_defaults(fn=cmd_news_check)

    s = sub.add_parser("broker", help="show or switch the broker (sim / ibkr-paper)")
    s.add_argument("name", nargs="?", choices=list(runtime.BROKERS))
    s.set_defaults(fn=cmd_broker)

    sub.add_parser("ibkr-check", help="connect to IB Gateway and compare the account with the journal").set_defaults(fn=cmd_ibkr_check)

    s = sub.add_parser("web-password", help="set the site password")
    s.add_argument("--generate", action="store_true", help="generate a strong password and print it")
    s.set_defaults(fn=cmd_web_password)

    s = sub.add_parser("web", help="run the site")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=18090)
    s.set_defaults(fn=cmd_web)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
