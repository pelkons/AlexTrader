"""NYSE trading calendar: sessions, open/close times (holidays and early closes included)."""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd


@lru_cache(maxsize=1)
def _cal():
    return xcals.get_calendar("XNYS")


def is_session(day: date) -> bool:
    return bool(_cal().is_session(pd.Timestamp(day)))


def session_bounds(day: date) -> tuple[datetime, datetime]:
    cal = _cal()
    ts = pd.Timestamp(day)
    return cal.session_open(ts).to_pydatetime(), cal.session_close(ts).to_pydatetime()


def is_open(now: datetime) -> bool:
    return bool(_cal().is_open_on_minute(pd.Timestamp(now), ignore_breaks=True))


def session_of(now: datetime) -> date | None:
    """The session date whose regular hours contain `now`, else None."""
    if not is_open(now):
        return None
    return _cal().minute_to_session(pd.Timestamp(now), direction="none").date()


def next_session(day: date) -> date:
    return _cal().date_to_session(pd.Timestamp(day), direction="next").date() if not is_session(day) else day


def previous_session(day: date) -> date:
    return _cal().previous_session(pd.Timestamp(next_session(day))).date()


def sessions_between(start: date, end: date) -> list[date]:
    return [s.date() for s in _cal().sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))]
