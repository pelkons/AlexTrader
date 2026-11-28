import json
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from conftest import IN_SESSION, legacy_limits
from trader.broker.base import BracketRequest
from trader.broker.sim import ibkr_fixed_commission
from trader.decisions import AnalystReport
from trader.engine import apply_report, guard_tick
from trader.limits import Limits, current_limits, current_mode, set_limits, set_mode
from trader.marketdata import Profile
from trader.portfolio import load_account

THESIS = "Сильный отчёт и пересмотр прогнозов вверх, сектор в восходящем тренде, институциональный спрос."


def buy(symbol="AAA", stop=95.0, **kw):
    d = {
        "action": "BUY", "symbol": symbol, "entry_type": "MARKET", "stop": stop, "target": None,
        "horizon_days": 10, "conviction": "high", "sector": "Technology", "thesis": THESIS,
        "catalyst": "отчёт", "invalidation": "закрытие ниже уровня пробоя", "risks": "общий рынок",
        "sources": ["https://example.com/news"],
    }
    d.update(kw)
    return d


def report(*decisions):
    return json.dumps({"run_id": "test-run", "market_view": "Рынок спокоен, индексы у максимумов, волатильность низкая.",
                       "decisions": list(decisions)})


def status(conn):
    return {r["symbol"] + ":" + r["action"]: (r["status"], r["reason"]) for r in conn.execute("SELECT * FROM decisions")}


# ---- limits ------------------------------------------------------------------------------------

def test_limits_are_versioned(conn):
    set_limits(conn, legacy_limits(risk_per_trade_pct=0.5), "user", "осторожнее")
    assert current_limits(conn).risk_per_trade_pct == 0.5
    assert conn.execute("SELECT COUNT(*) FROM limits_history").fetchone()[0] == 2


def test_limits_reject_inconsistent():
    with pytest.raises(ValidationError):
        Limits(drawdown_pause_pct=20, drawdown_kill_pct=15)
    with pytest.raises(ValidationError):
        Limits(unknown_field=1)


# ---- analyst report schema ---------------------------------------------------------------------

def test_report_requires_real_thesis():
    with pytest.raises(ValidationError):
        AnalystReport.model_validate_json(report(buy(thesis="купить")))


def test_report_rejects_stop_above_limit():
    with pytest.raises(ValidationError):
        AnalystReport.model_validate_json(report(buy(entry_type="LIMIT", limit_price=100, stop=101)))


def test_report_requires_sources():
    with pytest.raises(ValidationError):
        AnalystReport.model_validate_json(report(buy(sources=[])))
    with pytest.raises(ValidationError):
        AnalystReport.model_validate_json(report(buy(sources=["слышал в новостях"])))


def test_report_rejects_duplicate_symbol():
    with pytest.raises(ValidationError):
        AnalystReport.model_validate_json(report(buy(), buy()))


# ---- sizing and execution ----------------------------------------------------------------------

def test_buy_sized_by_risk_and_protected(conn, broker, data):
    # equity 10 000, risk 1% = $100, entry 100.5 (with buffer) − stop 95 = 5.5/share → 18 shares;
    # position cap 15% → 14 shares (1500 / 100.5). Position cap binds.
    verdicts = apply_report(conn, broker, data, report(buy()), IN_SESSION)
    assert verdicts[0].approved and verdicts[0].qty == 14
    broker.sync(IN_SESSION)
    acct = load_account(conn)
    assert acct.positions["AAA"].qty == 14
    fee = ibkr_fixed_commission(14, 100.0)
    assert acct.cash == pytest.approx(10_000 - 1400 - fee)
    stops = conn.execute("SELECT * FROM orders WHERE role='STOP'").fetchall()
    assert len(stops) == 1 and stops[0]["status"] == "WORKING" and stops[0]["stop_price"] == 95.0


def test_risk_per_trade_binds_with_wide_stop(conn, broker, data):
    verdicts = apply_report(conn, broker, data, report(buy(stop=85.0)), IN_SESSION)
    # $100 / (100.5 − 85) = 6.45 → 6 shares
    assert verdicts[0].qty == 6
    assert "риск на сделку" in verdicts[0].notes[-1]


def test_conviction_scales_risk(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=False,
                                   conviction_risk_multipliers={"high": 1.0, "medium": 0.75, "low": 0.5}), "user")
    verdicts = apply_report(conn, broker, data, report(buy(stop=85.0, conviction="low")), IN_SESSION)
    assert verdicts[0].qty == 3  # $50 / 15.5


def test_stop_triggers_with_gap_and_cancels_target(conn, broker, data):
    apply_report(conn, broker, data, report(buy(target=120.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 90.0  # gapped through the 95 stop
    broker.sync(IN_SESSION + timedelta(minutes=1))
    acct = load_account(conn)
    assert "AAA" not in acct.positions
    sell = conn.execute("SELECT * FROM fills WHERE side='SELL'").fetchone()
    assert sell["price"] == 90.0  # filled at the real price, not the stop
    target = conn.execute("SELECT status FROM orders WHERE role='TARGET'").fetchone()
    assert target["status"] == "CANCELLED"


def test_target_fills(conn, broker, data):
    apply_report(conn, broker, data, report(buy(target=110.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 111.0
    broker.sync(IN_SESSION + timedelta(minutes=1))
    assert load_account(conn).positions == {}
    assert conn.execute("SELECT status FROM orders WHERE role='STOP'").fetchone()["status"] == "CANCELLED"
    assert load_account(conn).realized > 0


def test_limit_entry_expires_unfilled(conn, broker, data):
    apply_report(conn, broker, data, report(buy(entry_type="LIMIT", limit_price=98.0, stop=93.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    assert load_account(conn).positions == {}
    broker.sync(IN_SESSION + timedelta(days=1))
    statuses = {r["role"]: r["status"] for r in conn.execute("SELECT role, status FROM orders")}
    assert statuses == {"ENTRY": "EXPIRED", "STOP": "CANCELLED"}


def test_partial_sell_resizes_stop(conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    rep = report({"action": "SELL", "symbol": "AAA", "fraction": 0.5, "reason": "фиксирую половину после роста"})
    apply_report(conn, broker, data, rep.replace("test-run", "run-2"), IN_SESSION + timedelta(minutes=1))
    broker.sync(IN_SESSION + timedelta(minutes=2))
    assert load_account(conn).positions["AAA"].qty == 7
    assert conn.execute("SELECT qty FROM orders WHERE role='STOP'").fetchone()["qty"] == 7


def test_broker_refuses_buy_without_cash(conn, broker, data):
    broker.submit_bracket(BracketRequest("AAA", 200, "MARKET", None, 90.0, None, None, None, None, None), IN_SESSION)
    broker.sync(IN_SESSION)
    assert load_account(conn).positions == {}
    assert conn.execute("SELECT status FROM orders WHERE role='ENTRY'").fetchone()["status"] == "REJECTED"


# ---- risk rules --------------------------------------------------------------------------------

def test_paused_blocks_buys_not_sells(conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    set_mode(conn, "PAUSED", "user")
    rep = report(buy("BBB", stop=47.0, sector="Energy"),
                 {"action": "SELL", "symbol": "AAA", "reason": "тезис сломан после новостей"})
    v = {x.decision.symbol: x for x in apply_report(conn, broker, data, rep.replace("test-run", "run-2"), IN_SESSION)}
    assert not v["BBB"].approved and "PAUSED" in v["BBB"].reason
    assert v["AAA"].approved


def test_max_positions(conn, broker, data):
    set_limits(conn, legacy_limits(max_positions=1), "user")
    v = apply_report(conn, broker, data, report(buy(), buy("BBB", stop=47.0, sector="Energy")), IN_SESSION)
    assert [x.approved for x in v] == [True, False]
    assert "максимум позиций" in v[1].reason


def test_sector_cap(conn, broker, data):
    set_limits(conn, legacy_limits(max_sector_pct=20), "user")
    v = apply_report(conn, broker, data, report(buy(), buy("CCC", stop=19.0)), IN_SESSION)
    # AAA takes ~1407 of the 2000 tech budget; CCC gets only the remainder
    assert v[0].approved and v[1].approved
    assert v[1].qty * 20.1 <= 2000 - 14 * 100 + 1


def test_earnings_blackout(conn, broker, data):
    data.profiles["AAA"] = Profile("AAA", "Technology", 5e8, 100.0, date(2026, 10, 13))
    v = apply_report(conn, broker, data, report(buy()), IN_SESSION)
    assert not v[0].approved and "отчёт" in v[0].reason


def test_illiquid_rejected(conn, broker, data):
    data.profiles["AAA"] = Profile("AAA", "Technology", 1e6, 100.0, None)
    v = apply_report(conn, broker, data, report(buy()), IN_SESSION)
    assert not v[0].approved and "оборот" in v[0].reason


def test_stop_too_far(conn, broker, data):
    v = apply_report(conn, broker, data, report(buy(stop=60.0)), IN_SESSION)
    assert not v[0].approved and "дальше лимита" in v[0].reason


def test_stop_can_only_move_up(conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    down = report({"action": "HOLD", "symbol": "AAA", "note": "тезис жив, даю больше места", "new_stop": 90.0})
    v = apply_report(conn, broker, data, down.replace("test-run", "run-2"), IN_SESSION)
    assert not v[0].approved
    up = report({"action": "HOLD", "symbol": "AAA", "note": "подтягиваю стоп под минимум", "new_stop": 97.0})
    v = apply_report(conn, broker, data, up.replace("test-run", "run-3"), IN_SESSION)
    assert v[0].approved
    assert conn.execute("SELECT stop_price FROM orders WHERE role='STOP'").fetchone()[0] == 97.0


def test_cannot_sell_what_is_not_held(conn, broker, data):
    v = apply_report(conn, broker, data, report({"action": "SELL", "symbol": "AAA", "reason": "просто так решил продать"}), IN_SESSION)
    assert not v[0].approved


def test_drawdown_kill_closes_everything(conn, broker, data):
    apply_report(conn, broker, data, report(buy(stop=90.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    guard_tick(conn, broker, data, IN_SESSION)  # open snapshot = peak
    set_limits(conn, legacy_limits(drawdown_pause_pct=0.2, drawdown_kill_pct=0.5), "user")
    data.prices["AAA"] = 91.0  # above the stop, but account down ~0.8%
    res = guard_tick(conn, broker, data, IN_SESSION + timedelta(minutes=1))
    assert res.get("killed")
    assert current_mode(conn)[0] == "KILLED"
    guard_tick(conn, broker, data, IN_SESSION + timedelta(minutes=2))
    assert load_account(conn).positions == {}


def test_invalid_report_is_journaled(conn, broker, data):
    with pytest.raises(ValidationError):
        apply_report(conn, broker, data, '{"run_id": "x"}', IN_SESSION)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind='report_invalid'").fetchone()[0] == 1


def test_accounting_invariant(conn, broker, data):
    apply_report(conn, broker, data, report(buy(), buy("BBB", stop=47.0, sector="Energy")), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices.update(AAA=104.0, BBB=46.0)
    broker.sync(IN_SESSION + timedelta(minutes=1))  # BBB stopped out
    acct = load_account(conn)
    prices = {"AAA": 104.0}
    unrealized = sum(p.qty * (prices[s] - p.avg_cost) for s, p in acct.positions.items())
    assert acct.equity(prices) - acct.deposits == pytest.approx(acct.realized + unrealized)


def test_stale_quote_does_not_fill(conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    data.ts = IN_SESSION - timedelta(minutes=30)
    broker.sync(IN_SESSION)
    assert load_account(conn).positions == {}
    data.ts = None
    broker.sync(IN_SESSION)
    assert load_account(conn).positions["AAA"].qty == 14


# ---- fractional shares and trailing stops -------------------------------------------------------

def test_fractional_sizing(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=True), "user")
    v = apply_report(conn, broker, data, report(buy()), IN_SESSION)
    assert v[0].qty == pytest.approx(14.9253, abs=1e-4)  # 1500 / 100.5, rounded down to 1/10 000
    broker.sync(IN_SESSION)
    assert load_account(conn).positions["AAA"].qty == pytest.approx(14.9253, abs=1e-4)


def test_fractional_lets_small_account_buy_expensive_stock(conn, broker, data):
    data.prices["AAA"] = 2000.0
    data.profiles["AAA"] = Profile("AAA", "Technology", 5e8, 2000.0, None)
    v = apply_report(conn, broker, data, report(buy(stop=1900.0)), IN_SESSION)
    assert not v[0].approved  # 15% of 10 000 < one share
    set_limits(conn, legacy_limits(allow_fractional=True), "user")
    v = apply_report(conn, broker, data, report(buy(stop=1900.0)).replace("test-run", "run-2"), IN_SESSION)
    assert v[0].approved and 0 < v[0].qty < 1


def test_min_order_value(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=True, min_order_value=2000), "user")
    v = apply_report(conn, broker, data, report(buy()), IN_SESSION)
    assert not v[0].approved and "минимума" in v[0].reason


def test_trailing_stop_follows_high_and_never_drops(conn, broker, data):
    apply_report(conn, broker, data, report(buy(trail_pct=5.0)), IN_SESSION)
    t = IN_SESSION
    broker.sync(t)  # entry at 100, stop 95
    for i, px in enumerate([104.0, 110.0, 107.0], start=1):
        data.prices["AAA"] = px
        broker.sync(t + timedelta(minutes=i))
    stop = conn.execute("SELECT stop_price, high_water FROM orders WHERE role='STOP'").fetchone()
    assert stop["high_water"] == 110.0 and stop["stop_price"] == pytest.approx(104.5)  # 110 × 0.95, not lowered at 107
    data.prices["AAA"] = 104.0
    broker.sync(t + timedelta(minutes=5))
    assert "AAA" not in load_account(conn).positions
    assert load_account(conn).realized > 0  # trailing locked in a profit


def test_trailing_waits_for_activation(conn, broker, data):
    apply_report(conn, broker, data, report(buy(trail_pct=5.0, trail_after=108.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 105.0
    broker.sync(IN_SESSION + timedelta(minutes=1))
    assert conn.execute("SELECT stop_price FROM orders WHERE role='STOP'").fetchone()[0] == 95.0
    data.prices["AAA"] = 109.0
    broker.sync(IN_SESSION + timedelta(minutes=2))
    assert conn.execute("SELECT stop_price FROM orders WHERE role='STOP'").fetchone()[0] == pytest.approx(103.55)


def test_hold_switches_on_trailing(conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    rep = report({"action": "HOLD", "symbol": "AAA", "note": "тренд сильный, веду трейлингом", "new_trail_pct": 4.0})
    v = apply_report(conn, broker, data, rep.replace("test-run", "run-2"), IN_SESSION)
    assert v[0].approved
    data.prices["AAA"] = 120.0
    broker.sync(IN_SESSION + timedelta(minutes=1))
    assert conn.execute("SELECT stop_price FROM orders WHERE role='STOP'").fetchone()[0] == pytest.approx(115.2)


def test_trailing_wider_than_limit_rejected(conn, broker, data):
    v = apply_report(conn, broker, data, report(buy(trail_pct=30.0)), IN_SESSION)
    assert not v[0].approved and "трейлинга" in v[0].reason


# ---- adding to a position ----------------------------------------------------------------------

REASON = "Компания подтвердила прогноз, пробой консолидации на объёме — тезис усилился, добавляю."


def add(symbol="AAA", stop=95.0, **kw):
    d = {"action": "ADD", "symbol": symbol, "entry_type": "MARKET", "stop": stop, "conviction": "high", "reason": REASON,
         "sources": ["https://example.com/news"]}
    d.update(kw)
    return d


def test_add_to_winner_grows_position_and_protection(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=False, max_position_pct=30), "user")
    apply_report(conn, broker, data, report(buy()), IN_SESSION)  # 18 shares: risk binds at 30% cap
    broker.sync(IN_SESSION)
    first = load_account(conn).positions["AAA"].qty
    data.prices["AAA"] = 110.0
    v = apply_report(conn, broker, data, report(add(stop=104.0)).replace("test-run", "run-2"), IN_SESSION + timedelta(minutes=1))
    assert v[0].approved, v[0].reason
    broker.sync(IN_SESSION + timedelta(minutes=2))
    total = load_account(conn).positions["AAA"].qty
    assert total == first + v[0].qty
    stop = conn.execute("SELECT qty, stop_price FROM orders WHERE role='STOP' AND status='WORKING'").fetchone()
    assert stop["qty"] == total and stop["stop_price"] == 104.0
    # whole position stays under the 30% position cap
    assert total * 110.0 <= 0.30 * (load_account(conn).equity({"AAA": 110.0})) + 110.0


def test_add_respects_position_cap(conn, broker, data):
    apply_report(conn, broker, data, report(buy()), IN_SESSION)  # 14 shares = 15% cap already used
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 101.0  # above the average cost, so only the cap can stop it
    v = apply_report(conn, broker, data, report(add(stop=96.0)).replace("test-run", "run-2"), IN_SESSION)
    assert not v[0].approved and "размер позиции" in v[0].reason


def test_average_down_blocked_by_default(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=False, max_position_pct=30), "user")
    apply_report(conn, broker, data, report(buy(stop=90.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 96.0
    v = apply_report(conn, broker, data, report(add(stop=91.0)).replace("test-run", "run-2"), IN_SESSION)
    assert not v[0].approved and "усреднение вниз" in v[0].reason
    set_limits(conn, legacy_limits(allow_fractional=False, max_position_pct=30, allow_average_down=True), "user")
    v = apply_report(conn, broker, data, report(add(stop=91.0)).replace("test-run", "run-3"), IN_SESSION)
    assert v[0].approved


def test_add_cannot_lower_stop(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=False, max_position_pct=30), "user")
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 105.0
    v = apply_report(conn, broker, data, report(add(stop=93.0)).replace("test-run", "run-2"), IN_SESSION)
    assert not v[0].approved and "только поднимать" in v[0].reason


def test_add_needs_position_and_buy_needs_none(conn, broker, data):
    v = apply_report(conn, broker, data, report(add()), IN_SESSION)
    assert not v[0].approved and "BUY" in v[0].reason
    apply_report(conn, broker, data, report(buy()).replace("test-run", "run-2"), IN_SESSION)
    broker.sync(IN_SESSION)
    v = apply_report(conn, broker, data, report(buy()).replace("test-run", "run-3"), IN_SESSION)
    assert not v[0].approved and "ADD" in v[0].reason


def test_add_does_not_use_a_position_slot(conn, broker, data):
    set_limits(conn, legacy_limits(allow_fractional=False, max_positions=1, max_position_pct=30), "user")
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 108.0
    v = apply_report(conn, broker, data, report(add(stop=100.0)).replace("test-run", "run-2"), IN_SESSION)
    assert v[0].approved


def test_closed_trades_round_trip(conn, broker, data):
    from trader.portfolio import closed_trades
    apply_report(conn, broker, data, report(buy(target=110.0)), IN_SESSION)
    broker.sync(IN_SESSION)
    data.prices["AAA"] = 111.0
    broker.sync(IN_SESSION + timedelta(minutes=1))
    trades = closed_trades(conn)
    assert len(trades) == 1 and trades[0].exit_roles == ["TARGET"]
    assert trades[0].pnl == pytest.approx(load_account(conn).realized)


def test_no_buys_in_first_hour_after_open_but_sells_work(conn, broker, data):
    from datetime import datetime, timezone

    open_t = datetime(2026, 10, 12, 13, 30, tzinfo=timezone.utc)
    apply_report(conn, broker, data, report(buy()), IN_SESSION)
    broker.sync(IN_SESSION)
    early = open_t + timedelta(days=1, minutes=59)  # Tuesday 10:29 New York
    v = apply_report(conn, broker, data, report(buy("BBB", stop=45.0), add(stop=96.0)).replace("test-run", "run-2"), early)
    assert [x.approved for x in v] == [False, False]
    assert all("первые 60 мин. после открытия" in x.reason for x in v)
    sell = {"action": "SELL", "symbol": "AAA", "fraction": 1.0, "reason": REASON}
    v = apply_report(conn, broker, data, report(sell).replace("test-run", "run-3"), early)
    assert v[0].approved
    v = apply_report(conn, broker, data, report(buy("BBB", stop=45.0)).replace("test-run", "run-4"),
                     open_t + timedelta(days=1, minutes=60))
    assert v[0].approved, v[0].reason


def test_new_buy_sized_by_target_share_of_account(conn, broker, data):
    set_limits(conn, Limits(allow_fractional=False), "user")  # weights 12 / 10 / 7 %
    v = apply_report(conn, broker, data, report(buy(conviction="medium", stop=97.0)), IN_SESSION)
    assert v[0].approved and v[0].qty == 9  # 10% of $10 000 at ~$100.5 with the slippage buffer; risk allows 28
    assert "целевая доля" in " ".join(v[0].notes)
    v = apply_report(conn, broker, data, report(buy("BBB", conviction="low", stop=48.0)).replace("test-run", "run-2"), IN_SESSION)
    assert v[0].qty == 13  # 7% of equity at ~$50.25


def test_settings_file_fills_environment_without_overriding(tmp_path, monkeypatch):
    from trader import settings

    f = tmp_path / "settings.env"
    f.write_text("# comment\nTRADER_TEST_A='one'\nTRADER_TEST_B=two\n")
    monkeypatch.setenv("TRADER_TEST_B", "set-by-env")
    monkeypatch.delenv("TRADER_TEST_A", raising=False)
    settings._load(f)
    import os
    assert os.environ["TRADER_TEST_A"] == "one"
    assert os.environ["TRADER_TEST_B"] == "set-by-env"
    monkeypatch.delenv("TRADER_TEST_A")
