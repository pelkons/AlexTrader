import json
from datetime import date
import re
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient

from conftest import IN_SESSION
from test_core import buy, report
from trader import runtime
from trader.broker.sim import SimBroker
from trader.engine import apply_report
from trader.limits import current_limits, current_mode
from trader.portfolio import load_account

PASSWORD = "correct-horse-battery"


@pytest.fixture
def client(conn, data, broker, tmp_path, monkeypatch):
    from trader.web import app as webapp, auth

    monkeypatch.setattr(auth, "STATE_DIR", tmp_path)
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / "web_auth.json")
    auth._failures.clear()
    auth.set_password(PASSWORD)
    db_path = conn.execute("PRAGMA database_list").fetchone()["file"]
    from trader import db as dbmod
    monkeypatch.setattr(webapp, "connect", lambda: dbmod.connect(db_path))
    monkeypatch.setattr(runtime, "market_data", lambda: data)
    monkeypatch.setattr(runtime, "broker", lambda c, d: SimBroker(c, d, slippage_bps=0.0))
    webapp._quote_cache.clear()
    return TestClient(webapp.app, base_url="https://testserver")


def login(client):
    r = client.post("/login", data={"password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return client


def csrf(client, path="/"):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


def test_pages_require_login(client):
    for path in ["/", "/runs", "/trades", "/limits", "/journal"]:
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and unquote_plus(r.headers["location"]) == "/login"


def test_wrong_password_and_throttle(client):
    for _ in range(8):
        r = client.post("/login", data={"password": "nope"}, follow_redirects=False)
        assert "Неверный" in unquote_plus(r.headers["location"]) or "попыток" in unquote_plus(r.headers["location"])
    r = client.post("/login", data={"password": PASSWORD}, follow_redirects=False)
    assert "попыток" in unquote_plus(r.headers["location"])  # locked out even with the right password


def test_all_pages_render(client, conn, broker, data):
    apply_report(conn, broker, data, report(buy(trail_pct=5.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    login(client)
    for path in ["/", "/runs", "/trades", "/limits", "/journal", "/stock/AAA"]:
        r = client.get(path)
        assert r.status_code == 200, path
    assert "AAA" in client.get("/").text
    assert "https://example.com/news" in client.get("/stock/AAA").text


def test_post_without_csrf_rejected(client, conn):
    login(client)
    r = client.post("/mode", data={"action": "pause"})
    assert r.status_code == 403
    assert current_mode(conn)[0] == "ACTIVE"


def test_pause_and_resume(client, conn):
    login(client)
    token = csrf(client)
    client.post("/mode", data={"action": "pause", "csrf": token})
    assert current_mode(conn)[0] == "PAUSED"
    client.post("/mode", data={"action": "resume", "csrf": token})
    assert current_mode(conn)[0] == "ACTIVE"


def test_kill_needs_confirmation_word(client, conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    login(client)
    token = csrf(client)
    r = client.post("/mode", data={"action": "kill", "csrf": token, "confirm": "да"})
    assert r.status_code == 400 and current_mode(conn)[0] == "ACTIVE"
    client.post("/mode", data={"action": "kill", "csrf": token, "confirm": "закрыть"})
    assert current_mode(conn)[0] == "KILLED"
    broker.sync(IN_SESSION)
    assert load_account(conn).positions == {}


def test_change_limits_from_site(client, conn):
    login(client)
    token = csrf(client, "/limits")
    form = {k: str(v) for k, v in current_limits(conn).model_dump().items() if not isinstance(v, (bool, dict))}
    form.update({"csrf": token, "risk_per_trade_pct": "0.5", "allow_fractional": "on", "comment": "осторожнее",
                 "conviction_risk_multipliers.high": "1", "conviction_risk_multipliers.medium": "0.75",
                 "conviction_risk_multipliers.low": "0.5"})
    r = client.post("/limits", data=form, follow_redirects=False)
    assert "сохранены" in unquote_plus(r.headers["location"])
    lim = current_limits(conn)
    assert lim.risk_per_trade_pct == 0.5 and lim.allow_fractional and not lim.allow_average_down
    assert not lim.news_reviews  # unchecked box on the form means off
    assert "осторожнее" in client.get("/limits").text


def test_every_limit_is_on_the_form(client, conn):
    login(client)
    html = client.get("/limits").text
    for name in current_limits(conn).model_dump():
        assert f'name="{name}' in html, name


def test_invalid_limits_rejected(client, conn):
    login(client)
    token = csrf(client, "/limits")
    form = {k: str(v) for k, v in current_limits(conn).model_dump().items() if not isinstance(v, (bool, dict))}
    form.update({"csrf": token, "drawdown_pause_pct": "20", "drawdown_kill_pct": "15"})
    r = client.post("/limits", data=form, follow_redirects=False)
    assert "error" in unquote_plus(r.headers["location"])
    assert current_limits(conn).drawdown_kill_pct == 15


def test_deposit_and_withdraw_limit(client, conn):
    login(client)
    token = csrf(client, "/limits")
    client.post("/cash", data={"csrf": token, "amount": "500", "note": "пополнение"})
    assert load_account(conn).cash == 10_500
    r = client.post("/cash", data={"csrf": token, "amount": "-20000"}, follow_redirects=False)
    assert "error" in unquote_plus(r.headers["location"]) and load_account(conn).cash == 10_500


def test_security_headers(client):
    r = client.get("/login")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]


def test_runs_reviews_and_playbook_render(client, conn, broker, data, tmp_path, monkeypatch):
    import json as _json
    from datetime import timedelta
    from trader.db import iso, log_event, transaction
    from trader.portfolio import closed_trades
    from trader.web import app as webapp

    runs = tmp_path / "runs"
    (runs / "2026-10-12" / "intraday-1130").mkdir(parents=True)
    (runs / "2026-10-12" / "evening").mkdir(parents=True)
    (runs / "2026-10-12" / "analysis.md").write_text("# Утро\nтекст")
    (runs / "2026-10-12" / "intraday-1130" / "analysis.md").write_text("# Внепланово\n**AAA** упала")
    (runs / "2026-10-12" / "evening" / "analysis.md").write_text("# Вечер\nразбор")
    pb = tmp_path / "playbook.md"
    pb.write_text("# Плейбук\n## Что работает\n- входы после отката")
    (tmp_path / "playbook_history").mkdir()
    (tmp_path / "playbook_history" / "2026-10-16.md").write_text("# Старый")
    monkeypatch.setattr(webapp, "RUNS", runs)
    monkeypatch.setattr(webapp, "PLAYBOOK", pb)

    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 90.0
    broker.sync(IN_SESSION + timedelta(minutes=1))
    t = closed_trades(conn)[0]
    body = {"symbol": "AAA", "closed_ts": t.closed_ts, "thesis_verdict": "ошибочный", "what_happened": "x" * 40,
            "execution": "y" * 20, "missed": "сектор", "lesson": "не входить против сектора"}
    with transaction(conn):
        conn.execute("INSERT INTO trade_reviews (ts, run_id, symbol, opened_ts, closed_ts, pnl, body) VALUES (?,?,?,?,?,?,?)",
                     (iso(IN_SESSION), "2026-10-12-evening", "AAA", t.opened_ts, t.closed_ts, t.pnl, _json.dumps(body, ensure_ascii=False)))
        log_event(conn, "review_requested", {"run_id": "2026-10-12-intraday-1130", "session": "2026-10-12", "symbols": ["AAA"],
                                             "triggers": [{"symbol": "AAA", "detail": "цена −5%"}]})
    login(client)
    r = client.get("/runs")
    assert "Внеплановый разбор" in r.text and "Вечерний разбор" in r.text and "цена −5%" in r.text
    assert "<strong>AAA</strong>" in client.get("/runs/2026-10-12/intraday-1130").text
    assert "не входить против сектора" in client.get("/runs/2026-10-12/evening").text
    assert "не входить против сектора" in client.get("/trades").text
    assert "не входить против сектора" in client.get("/stock/AAA").text
    p = client.get("/playbook").text
    assert "входы после отката" in p and "2026-10-16" in p
    assert "Старый" in client.get("/playbook/2026-10-16").text
    assert client.get("/runs/2026-10-12/../../etc").status_code == 404


def test_ibkr_credentials_saved_privately(client, tmp_path, monkeypatch):
    env = tmp_path / "ibkr.env"
    monkeypatch.setattr(runtime, "ibkr_env_path", lambda: env)
    monkeypatch.setattr(runtime, "config_path", lambda: tmp_path / "broker.json")
    login(client)
    token = csrf(client, "/broker")
    r = client.post("/broker/credentials", data={"csrf": token, "user": "paper1", "password": "s3cret $pw#"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert env.read_text().splitlines()[1:] == ["TWS_USERID=paper1", "TWS_PASSWORD='s3cret $pw#'"]
    assert env.stat().st_mode & 0o777 == 0o600
    page_text = client.get("/broker").text
    assert "paper1" in page_text and "s3cret" not in page_text and "сохранён" in page_text
    client.post("/broker/credentials", data={"csrf": token, "user": "paper2", "password": ""})
    assert "TWS_PASSWORD='s3cret $pw#'" in env.read_text()  # empty field keeps the saved password
    r = client.post("/broker/credentials", data={"csrf": token, "user": "bad\nTWS_X=1", "password": ""},
                    follow_redirects=False)
    assert "TWS_X" not in env.read_text()
    assert "TWS_X" not in env.read_text()
    client.post("/broker/credentials", data={"csrf": token, "user": "paper2", "password": "it's"})
    assert "it's" not in env.read_text()
    assert "s3cret" not in client.get("/journal").text


def test_chart_indexes_start_at_first_known_price(conn):
    from trader.web.app import _chart

    for ts, eq, spy in [("2026-10-14T13:30:00+00:00", 10_000, None), ("2026-10-14T19:58:00+00:00", 10_000, 700.0),
                        ("2026-10-15T19:58:00+00:00", 10_100, 707.0)]:
        conn.execute("INSERT INTO equity_snapshots (ts, session, kind, equity, cash, positions, benchmarks) VALUES (?,?,?,?,?,?,?)",
                     (ts, ts[:10], "close", eq, eq, "{}", json.dumps({"SPY": spy, "QQQ": spy})))
    pts = _chart(conn, {"equity": None, "prices": {}})["points"]
    assert "spy" not in pts[0] and pts[1]["spy"] == 100.0 and pts[2]["spy"] == 101.0 and pts[2]["acct"] == 101.0


def test_english_pages_have_no_russian_ui(client, conn, broker, data):
    apply_report(conn, broker, data, report(buy(trail_pct=5.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    login(client)
    r = client.get("/lang/en?next=/limits", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/limits"
    for path in ["/", "/runs", "/trades", "/playbook", "/limits", "/broker", "/journal", "/stock/AAA"]:
        page = client.get(path)
        assert page.status_code == 200, path
        assert 'lang="en"' in page.text
        if path in ("/runs", "/playbook", "/trades", "/stock/AAA"):  # these show the analyst's own Russian text
            continue
        text = re.sub(r"<(script|style)\b.*?</\1>", "", page.text, flags=re.S)
        left = set(re.findall(r"[А-Яа-яЁё][А-Яа-яЁё\w ,.\-—]*", re.sub(r"<[^>]+>", " ", text)))
        assert not left, (path, left)
    assert "Overview" in client.get("/").text
    client.get("/lang/ru")
    assert "Обзор" in client.get("/").text


def test_language_switch_rejects_bad_input(client):
    assert client.get("/lang/xx", follow_redirects=False).status_code == 404
    r = client.get("/lang/en?next=//evil.example", follow_redirects=False)
    assert r.headers["location"] == "/"
    assert 'lang="en"' in client.get("/login").text
    assert "Log in" in client.get("/login").text


def test_audit_page(client, tmp_path, monkeypatch):
    from trader import audit

    monkeypatch.setattr(audit, "AUDITS", tmp_path / "audits")
    login(client)
    assert "Аудитов пока нет" in client.get("/audit").text
    rep = audit.AuditReport(
        run_id="2026-10-16-audit", verdict="мало данных",
        sample_note="Закрыто 2 сделки — этого мало для выводов о навыке.",
        findings=[audit.Finding(kind="гипотеза", pattern="stop-too-tight", title="Стопы близко к шуму", confidence="низкая",
                                evidence="AAA и BBB выбило стопом, затем цена вернулась выше входа (+4%, +6%).",
                                recommendation="Проверить стоп по ATR на следующих входах.")],
        playbook_check="Правила плейбука пока не подтверждены и не опровергнуты.",
        previous_followup="Прошлых аудитов не было.", for_analyst=["Сверять стоп с ATR."],
        summary="Данных мало, явных ошибок процесса нет; одна гипотеза про близкие стопы.")
    audit.save(rep, date(2026, 10, 16), "# Отчёт\n\nВсё спокойно.")
    page = client.get("/audit").text
    assert "Всё спокойно" in page and "мало данных" in page
    assert "Стопы близко к шуму" in audit.latest_for_analyst()
    client.get("/lang/en")
    assert "not enough data" in client.get("/audit").text


def test_scorecard_builds_on_real_trades(conn, broker, data):
    from trader import audit
    from trader.db import utcnow

    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    card = audit.build_scorecard(conn, data, IN_SESSION)
    assert "Открытые позиции" in card and "AAA" in card and "Решения аналитика" in card


def test_audit_streak_is_told_to_the_analyst(tmp_path, monkeypatch):
    from trader import audit

    monkeypatch.setattr(audit, "AUDITS", tmp_path / "audits")

    def rep(run, pattern):
        return audit.AuditReport(
            run_id=run, verdict="мало данных", sample_note="Выборка маленькая, выводы предварительные.",
            findings=[audit.Finding(kind="что было бы, если", pattern=pattern, title="Стоп был слишком близко",
                                    confidence="средняя", recommendation="Проверить стоп по ATR.",
                                    evidence="MPC: после выхода цена за 10 дней +6.5% от цены выхода.")],
            playbook_check="Правила пока не опровергнуты.", previous_followup="Прошлых замечаний не было.",
            for_analyst=[], summary="Одно повторяющееся замечание про близкий стоп, данных пока мало.")

    audit.save(rep("2026-10-30-audit", "stop-too-tight"), date(2026, 10, 30), "# a")
    assert "Повторяется" not in audit.latest_for_analyst()
    audit.save(rep("2026-11-06-audit", "stop-too-tight"), date(2026, 11, 6), "# b")
    text = audit.latest_for_analyst()
    assert "Повторяется 2 недели подряд" in text and "stop-too-tight" in text
    audit.save(rep("2026-11-13-audit", "entry-after-gap"), date(2026, 11, 13), "# c")
    assert "Повторяется" not in audit.latest_for_analyst()  # a different pattern starts a new streak
