import os

os.environ["TRADER_SETTINGS"] = os.devnull  # tests never read the owner's var/settings.env

from datetime import datetime, timezone

import pytest

from trader.broker.sim import SimBroker
from trader.db import connect, iso
from trader.limits import Limits, set_limits, set_mode
from trader.marketdata import FakeData, Profile

# Monday 2026-10-12, 11:00 New York — regular session
IN_SESSION = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)


def legacy_limits(**kw) -> Limits:
    """Limits where only the risk arithmetic sizes a buy (target share = position cap)."""
    cap = kw.get("max_position_pct", 15.0)
    kw.setdefault("position_weights", {"high": cap, "medium": cap, "low": cap})
    return Limits(**kw)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    c.execute("INSERT INTO cash_flows (ts, amount, note) VALUES (?, ?, ?)", (iso(IN_SESSION), 10_000.0, "start"))
    set_limits(c, legacy_limits(allow_fractional=False), "test")  # most tests check whole-share arithmetic
    set_mode(c, "ACTIVE", "test")
    return c


@pytest.fixture
def data():
    return FakeData(
        prices={"AAA": 100.0, "BBB": 50.0, "CCC": 20.0, "SPY": 500.0, "QQQ": 400.0},
        profiles={
            "AAA": Profile("AAA", "Technology", 5e8, 100.0, None),
            "BBB": Profile("BBB", "Energy", 5e8, 50.0, None),
            "CCC": Profile("CCC", "Technology", 5e8, 20.0, None),
        },
    )


@pytest.fixture
def broker(conn, data):
    return SimBroker(conn, data, slippage_bps=0.0)
