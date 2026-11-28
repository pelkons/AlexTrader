import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import IN_SESSION, legacy_limits
from test_core import buy, report
from trader import analyst, scheduler
from trader.db import log_event, transaction

OPEN = datetime(2026, 10, 12, 13, 30, tzinfo=timezone.utc)  # 09:30 New York


@pytest.fixture
def runs(tmp_path, monkeypatch):
    d = tmp_path / "runs"
    monkeypatch.setattr(analyst, "RUNS", d)
    return d


def _tick(conn, broker, data, now, started):
    return scheduler.tick(conn, broker, data, now, start_analyst=lambda kind: started.append((kind, now)))


def _finish(conn, runs, body):
    (runs / "2026-10-12").mkdir(parents=True, exist_ok=True)
    (runs / "2026-10-12" / "report.json").write_text(body)
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": "2026-10-12-morning"})
        log_event(conn, "analyst_finished", {"run_id": "2026-10-12-morning"})


def test_analyst_starts_90_minutes_before_open(conn, broker, data, runs):
    started = []
    _tick(conn, broker, data, OPEN - timedelta(minutes=91), started)
    assert started == []
    _tick(conn, broker, data, OPEN - timedelta(minutes=90), started)
    assert len(started) == 1


def test_no_analyst_on_holiday(conn, broker, data, runs):
    started = []
    _tick(conn, broker, data, datetime(2026, 11, 26, 13, 0, tzinfo=timezone.utc), started)  # Thanksgiving
    assert started == []


def test_report_executes_after_the_no_buys_hour_once(conn, broker, data, runs):
    body = report(buy()).replace("test-run", "2026-10-12-morning")
    _finish(conn, runs, body)
    started = []
    assert "executed" not in _tick(conn, broker, data, OPEN + timedelta(minutes=59), started)
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=60), started)
    assert res["executed"][0][:3] == ("BUY", "AAA", True)
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=61), started)
    assert "executed" not in res
    assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1


def test_missing_report_skipped_after_deadline(conn, broker, data, runs):
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": "2026-10-12-morning"})
    assert "skipped" not in _tick(conn, broker, data, OPEN + timedelta(minutes=115), [])
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=116), [])
    assert res["skipped"] == "аналитик не успел к сроку"
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='report_skipped'").fetchone()[0] == 1


def test_invalid_report_skipped_not_retried(conn, broker, data, runs):
    _finish(conn, runs, '{"run_id": "2026-10-12-morning"}')
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=60), [])
    assert "executed_error" in res
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=61), [])
    assert "executed_error" not in res


def test_short_no_buys_window_executes_earlier_but_never_before_five_minutes(conn, broker, data, runs):
    from trader.limits import current_limits, set_limits as _set

    _set(conn, current_limits(conn).model_copy(update={"no_buys_after_open_min": 0}), "test")
    _finish(conn, runs, report(buy()).replace("test-run", "2026-10-12-morning"))
    assert "executed" not in _tick(conn, broker, data, OPEN + timedelta(minutes=4), [])
    assert _tick(conn, broker, data, OPEN + timedelta(minutes=5), [])["executed"][0][2] is True


# ---- intraday reviews ---------------------------------------------------------------------------

from trader.engine import snapshot
from trader.limits import Limits, set_limits
from trader.marketdata import Profile
from trader.news import Headline, check_positions
from trader.portfolio import load_account

MID = OPEN + timedelta(hours=2)


def _hold_aaa(conn, broker, data, runs):
    """Buy AAA on the previous session and leave a close snapshot at 100."""
    prev = datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc)
    apply_report(conn, broker, data, report(buy()).replace("test-run", "2026-10-09-morning"), prev)
    broker.sync(prev)
    snapshot(conn, "2026-10-09", "close", load_account(conn), dict(data.prices), prev)


def _requests(conn):
    return [json.loads(r["payload"]) for r in conn.execute("SELECT payload FROM events WHERE kind='review_requested'")]


from trader.engine import apply_report


def test_big_move_requests_intraday_review(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    started = []
    data.prices["AAA"] = 103.0  # +3% < 4% threshold
    _tick(conn, broker, data, MID, started)
    assert _requests(conn) == []
    data.prices["AAA"] = 104.5
    res = _tick(conn, broker, data, MID + timedelta(minutes=1), started)
    req = res["review_requested"]
    assert req["symbols"] == ["AAA"] and req["triggers"][0]["kind"] == "move"
    assert started[-1][0] == "intraday"
    # busy: no second request while the first is not finished
    data.prices["AAA"] = 110.0
    _tick(conn, broker, data, MID + timedelta(minutes=2), started)
    assert len(_requests(conn)) == 1


def test_next_trigger_measured_from_last_review(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    data.prices["AAA"] = 105.0
    req = _tick(conn, broker, data, MID, [])["review_requested"]
    with transaction(conn):
        log_event(conn, "analyst_finished", {"run_id": req["run_id"]})
    data.prices["AAA"] = 107.0  # +1.9% from the reviewed 105 → nothing
    assert "review_requested" not in _tick(conn, broker, data, MID + timedelta(minutes=5), [])
    data.prices["AAA"] = 109.5  # +4.3% from 105 → review
    assert "review_requested" in _tick(conn, broker, data, MID + timedelta(minutes=6), [])


def test_daily_review_cap(conn, broker, data, runs):
    set_limits(conn, legacy_limits(allow_fractional=False, max_intraday_reviews=1), "user")
    _hold_aaa(conn, broker, data, runs)
    data.prices["AAA"] = 105.0
    req = _tick(conn, broker, data, MID, [])["review_requested"]
    with transaction(conn):
        log_event(conn, "analyst_finished", {"run_id": req["run_id"]})
    data.prices["AAA"] = 112.0
    assert "review_requested" not in _tick(conn, broker, data, MID + timedelta(minutes=5), [])


def test_no_reviews_near_open_or_close(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    data.prices["AAA"] = 110.0
    assert "review_requested" not in _tick(conn, broker, data, OPEN + timedelta(minutes=10), [])
    close = datetime(2026, 10, 12, 20, 0, tzinfo=timezone.utc)
    assert "review_requested" not in _tick(conn, broker, data, close - timedelta(minutes=10), [])


def test_material_news_requests_review(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    with transaction(conn):
        log_event(conn, "news_material", {"session": "2026-10-12", "symbol": "AAA", "summary": "регулятор начал расследование",
                                          "headlines": [{"title": "Probe", "link": "https://x.com/a", "source": "Reuters"}]})
    req = _tick(conn, broker, data, MID, [])["review_requested"]
    t = req["triggers"][0]
    assert t["kind"] == "news" and "расследование" in t["detail"] and t["headlines"][0]["source"] == "Reuters"
    with transaction(conn):
        log_event(conn, "analyst_finished", {"run_id": req["run_id"]})
    assert "review_requested" not in _tick(conn, broker, data, MID + timedelta(minutes=3), [])  # handled once


def _finish_intraday(conn, runs, rid, body):
    d = runs / "2026-10-12" / rid[len("2026-10-12-"):]
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.json").write_text(body.replace("test-run", rid))
    with transaction(conn):
        log_event(conn, "analyst_finished", {"run_id": rid})


def test_intraday_report_executes_sell(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    data.prices["AAA"] = 95.5
    req = _tick(conn, broker, data, MID, [])["review_requested"]
    _finish_intraday(conn, runs, req["run_id"],
                     report({"action": "SELL", "symbol": "AAA", "reason": "тезис сломан: компания снизила прогноз"}))
    res = _tick(conn, broker, data, MID + timedelta(minutes=5), [])
    assert res["intraday_executed"][0][:3] == ("SELL", "AAA", True)
    broker.sync(MID + timedelta(minutes=6))
    assert load_account(conn).positions == {}


def test_intraday_report_cannot_buy_new(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    data.prices["AAA"] = 95.5
    req = _tick(conn, broker, data, MID, [])["review_requested"]
    _finish_intraday(conn, runs, req["run_id"], report(buy("BBB", stop=47.0, sector="Energy")))
    res = _tick(conn, broker, data, MID + timedelta(minutes=5), [])
    assert "intraday_executed_error" in res
    assert conn.execute("SELECT COUNT(*) FROM decisions WHERE symbol='BBB'").fetchone()[0] == 0


# ---- news check ---------------------------------------------------------------------------------

def test_news_check_dedupes_and_flags_material(conn, broker, data, runs):
    _hold_aaa(conn, broker, data, runs)
    now = MID
    items = [Headline("AAA", "AAA cuts guidance", "https://x.com/1", "Reuters", now - timedelta(minutes=20)),
             Headline("AAA", "5 stocks to buy now", "https://x.com/2", "Fool", now - timedelta(minutes=10)),
             Headline("AAA", "Old news", "https://x.com/3", "Reuters", now - timedelta(days=3))]
    calls = []

    def judge(sym, thesis, inv, fresh):
        calls.append([h.title for h in fresh])
        return {"material": True, "summary": "снижен прогноз", "headlines": [{"title": fresh[0].title, "link": fresh[0].link, "source": "Reuters"}]}

    out = check_positions(conn, now, judge=judge, fetcher=lambda s: items)
    assert calls == [["AAA cuts guidance", "5 stocks to buy now"]]  # old news filtered
    assert out[0]["material"]
    check_positions(conn, now + timedelta(minutes=15), judge=judge, fetcher=lambda s: items)
    assert len(calls) == 1  # nothing new → no second judgement
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='news_material'").fetchone()[0] == 1


# ---- evening ------------------------------------------------------------------------------------

CLOSE = datetime(2026, 10, 12, 20, 0, tzinfo=timezone.utc)


def test_evening_skipped_without_trades_midweek(conn, broker, data, runs):
    started = []
    _tick(conn, broker, data, CLOSE + timedelta(minutes=31), started)
    assert started == []
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='evening_skipped'").fetchone()[0] == 1


def test_evening_runs_after_closed_trade(conn, broker, data, runs):
    apply_report(conn, broker, data, report(buy()).replace("test-run", "2026-10-12-morning"), MID)
    broker.sync(MID)
    data.prices["AAA"] = 90.0
    broker.sync(MID + timedelta(minutes=1))  # stopped out
    started = []
    _tick(conn, broker, data, CLOSE + timedelta(minutes=29), started)
    assert ("evening", CLOSE + timedelta(minutes=29)) not in started
    _tick(conn, broker, data, CLOSE + timedelta(minutes=30), started)
    assert started[-1][0] == "evening"


def test_friday_is_last_session_of_week():
    from datetime import date
    assert analyst.is_last_session_of_week(date(2026, 10, 16))
    assert not analyst.is_last_session_of_week(date(2026, 10, 15))
    assert not analyst.is_last_session_of_week(date(2026, 11, 25))  # Thanksgiving week: Friday 27th is a half day
    assert analyst.is_last_session_of_week(date(2026, 11, 27))


def test_evening_run_stores_reviews_and_playbook(conn, broker, data, runs, tmp_path, monkeypatch):
    from datetime import date
    apply_report(conn, broker, data, report(buy()).replace("test-run", "2026-10-16-morning"), MID)
    broker.sync(MID)
    data.prices["AAA"] = 90.0
    broker.sync(MID + timedelta(minutes=1))
    trade = analyst.closed_trades(conn)[0]
    db_path = conn.execute("PRAGMA database_list").fetchone()["file"]
    from trader import db as dbmod
    monkeypatch.setattr(analyst, "connect", lambda: dbmod.connect(db_path))
    monkeypatch.setattr(analyst, "_common_files", lambda d, now: d.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(analyst, "PLAYBOOK", tmp_path / "playbook.md")

    def fake_invoke(rid, kind, d, prompt, now):
        assert "AAA" in (d / "closed_trades.md").read_text()
        (d / "playbook.md").write_text("# Плейбук\n- Что работает: …")
        (d / "evening.json").write_text(json.dumps({
            "run_id": rid, "playbook_updated": True, "summary": "День закрыт стопом по AAA, урок записан.",
            "reviews": [{"symbol": "AAA", "closed_ts": trade.closed_ts, "thesis_verdict": "ошибочный",
                         "what_happened": "Цена ушла ниже уровня пробоя на общем падении сектора и закрыла позицию по стопу.",
                         "execution": "Стоп стоял по уровню, размер по риску.", "missed": "Слабость сектора накануне.",
                         "lesson": "Не входить в пробой, если сектор ниже 50-дневной средней."}]}))
        return {"run_id": rid, "kind": kind}

    monkeypatch.setattr(analyst, "_invoke", fake_invoke)
    res = analyst.run_evening(date(2026, 10, 16), MID)
    assert res["report_valid"] and res["reviews_saved"] == 1 and res["playbook_updated"]
    assert (tmp_path / "playbook.md").read_text().startswith("# Плейбук")
    assert (tmp_path / "playbook_history" / "2026-10-16.md").exists()
    assert analyst.evening_due(conn, date(2026, 10, 16))[0] == []  # reviewed trades are not reviewed again


# ---- free cash: user rule "at most max_free_cash idle" -----------------------------------------

def _morning_done(conn):
    with transaction(conn):
        log_event(conn, "report_received", {"run_id": "2026-10-12-morning"})


def _finish_round(conn, runs, rid, body=None):
    if body is not None:
        d = runs / "2026-10-12" / rid[len("2026-10-12-"):]
        d.mkdir(parents=True, exist_ok=True)
        (d / "report.json").write_text(body)
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": rid})
        log_event(conn, "analyst_finished", {"run_id": rid})


def test_idle_cash_starts_invest_rounds_up_to_three_a_day(conn, broker, data, runs):
    _morning_done(conn)
    started = []
    t = OPEN + timedelta(minutes=90)
    res = _tick(conn, broker, data, t, started)
    req = res["invest_requested"]
    assert req["round"] == 1 and req["free_cash"] == 10_000 and ("invest", t) in started
    assert "invest_requested" not in _tick(conn, broker, data, t + timedelta(minutes=1), started)  # round busy
    for n in (2, 3):
        _finish_round(conn, runs, req["run_id"])  # analyst found nothing
        _tick(conn, broker, data, t + timedelta(minutes=1), started)  # journals the missing report
        t += timedelta(minutes=12)
        req = _tick(conn, broker, data, t, started)["invest_requested"]
        assert req["round"] == n
    _finish_round(conn, runs, req["run_id"])
    _tick(conn, broker, data, t + timedelta(minutes=1), started)
    assert "invest_requested" not in _tick(conn, broker, data, t + timedelta(minutes=15), started)
    assert len([s for s in started if s[0] == "invest"]) == 3


def test_invest_round_executes_buys_only(conn, broker, data, runs):
    _morning_done(conn)
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=90), [])
    rid = res["invest_requested"]["run_id"]
    sell = {"action": "SELL", "symbol": "BBB", "fraction": 1.0, "reason": "Тезис сломан, выхожу из позиции целиком."}
    _finish_round(conn, runs, rid, report(buy(), sell).replace("test-run", rid))
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=91), [])
    assert "только BUY и ADD" in res["invest_executed_error"]
    rid2 = _tick(conn, broker, data, OPEN + timedelta(minutes=105), [])["invest_requested"]["run_id"]
    _finish_round(conn, runs, rid2, report(buy()).replace("test-run", rid2))
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=106), [])
    assert res["invest_executed"][0][:3] == ("BUY", "AAA", True)


def test_no_invest_round_while_buys_are_blocked_or_before_morning(conn, broker, data, runs):
    from trader.limits import set_mode

    assert "invest_requested" not in _tick(conn, broker, data, OPEN + timedelta(minutes=90), [])  # morning first
    _morning_done(conn)
    set_mode(conn, "PAUSED", "test")
    assert "invest_requested" not in _tick(conn, broker, data, OPEN + timedelta(minutes=91), [])
    set_mode(conn, "ACTIVE", "test")
    assert "invest_requested" not in _tick(conn, broker, data, OPEN + timedelta(minutes=30), [])  # first hour


def test_small_remainder_tops_up_held_stocks(conn, broker, data, runs):
    from trader.engine import free_cash

    set_limits(conn, legacy_limits(allow_fractional=False, max_position_pct=100, max_sector_pct=100,
                                   risk_per_trade_pct=5, position_weights={"high": 96, "medium": 96, "low": 96}), "user")
    apply_report(conn, broker, data, report(buy("AAA", stop=97.0)), IN_SESSION)  # 96% target: 95 shares, ~$499 left
    broker.sync(IN_SESSION)
    _morning_done(conn)
    before = free_cash(conn, {"AAA": 100.0})
    assert 10 < before < 0.05 * 10_000  # too little for a new idea
    data.prices["AAA"] = 101.0  # above the average cost (averaging down stays forbidden)
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=120), [])
    assert "invest_requested" not in res and sum(res["top_up"].values()) >= 1
    broker.sync(OPEN + timedelta(minutes=121))
    assert free_cash(conn, {"AAA": 101.0}) < 101.0 + 1  # less than one more share


def test_no_invest_round_when_all_position_slots_are_taken(conn, broker, data, runs):
    set_limits(conn, legacy_limits(allow_fractional=False, max_positions=1), "user")
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    _morning_done(conn)
    res = _tick(conn, broker, data, OPEN + timedelta(minutes=120), [])
    assert "invest_requested" not in res  # a new stock could not be bought anyway


# ---- weekly audit -------------------------------------------------------------------------------

FRI_CLOSE = datetime(2026, 10, 16, 20, 0, tzinfo=timezone.utc)


def test_audit_waits_for_the_evening_run_on_the_last_session_of_the_week(conn, broker, data, runs):
    started = []
    t = FRI_CLOSE + timedelta(minutes=31)
    _tick(conn, broker, data, t, started)
    assert [k for k, _ in started] == ["evening"]  # weekly playbook update starts the evening run
    _tick(conn, broker, data, t + timedelta(minutes=1), started)
    assert "audit" not in [k for k, _ in started]  # evening has not finished yet
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": "2026-10-16-evening"})
        log_event(conn, "analyst_finished", {"run_id": "2026-10-16-evening"})
    _tick(conn, broker, data, t + timedelta(minutes=2), started)
    assert [k for k, _ in started].count("audit") == 1
    with transaction(conn):
        log_event(conn, "analyst_started", {"run_id": "2026-10-16-audit"})
    _tick(conn, broker, data, t + timedelta(minutes=3), started)
    assert [k for k, _ in started].count("audit") == 1  # once


def test_no_audit_midweek(conn, broker, data, runs):
    started = []
    _tick(conn, broker, data, CLOSE + timedelta(minutes=40), started)
    assert "audit" not in [k for k, _ in started]


# ---- Hermes as the analyst's agent ----------------------------------------------------------------

def _hermes_profile(tmp_path, monkeypatch, **terminal):
    import yaml

    monkeypatch.setattr(analyst.Path, "home", classmethod(lambda cls: tmp_path))
    prof = tmp_path / ".hermes" / "profiles" / "trader-analyst"
    prof.mkdir(parents=True)
    term = {"backend": "docker", "docker_mount_cwd_to_workspace": True, "container_persistent": False,
            "docker_volumes": []} | terminal
    (prof / "config.yaml").write_text(yaml.safe_dump({"terminal": term, "approvals": {"mode": "off"}}))


def test_hermes_runs_only_in_a_docker_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(analyst.Path, "home", classmethod(lambda cls: tmp_path))
    assert "not found" in analyst.hermes_isolation_problem()
    _hermes_profile(tmp_path, monkeypatch)
    assert analyst.hermes_isolation_problem() is None


@pytest.mark.parametrize("bad", [{"backend": "local"}, {"docker_mount_cwd_to_workspace": False},
                                 {"docker_volumes": ["/home/user:/h"]}, {"container_persistent": True}])
def test_hermes_refused_when_not_isolated(tmp_path, monkeypatch, bad):
    _hermes_profile(tmp_path, monkeypatch, **bad)
    assert analyst.hermes_isolation_problem()


def test_hermes_invocation_is_refused_without_isolation(tmp_path, monkeypatch, conn):
    monkeypatch.setattr(analyst.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(analyst, "AGENT", "hermes")
    res = analyst._invoke("2026-10-12-morning", "morning", tmp_path, "prompt", datetime.now(timezone.utc))
    assert res["is_error"] and "isolation" in res["error"]
