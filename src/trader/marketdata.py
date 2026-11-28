"""Market data behind one small interface.

The dry run uses free Yahoo data; later the IBKR feed implements the same interface.
Only completed one-minute bars are used: a bar that is still forming is never treated as a price.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

import pandas as pd

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: float
    ts: datetime  # end of the last completed bar, UTC


@dataclass(frozen=True)
class Profile:
    symbol: str
    sector: str | None
    avg_dollar_volume: float | None  # 20-day average close × volume
    last_close: float | None
    next_earnings: date | None


class MarketData(Protocol):
    def quotes(self, symbols: list[str], now: datetime) -> dict[str, Quote]: ...
    def profile(self, symbol: str) -> Profile: ...
    def daily_bars(self, symbol: str, days: int) -> pd.DataFrame: ...


class YahooData:
    """Free delayed-ish data from Yahoo Finance. Good enough for a dry run, not for live money."""

    def __init__(self) -> None:
        import yfinance  # imported lazily so tests do not need network

        self._yf = yfinance
        self._profiles: dict[str, Profile] = {}

    def quotes(self, symbols: list[str], now: datetime) -> dict[str, Quote]:
        symbols = sorted(set(symbols))
        if not symbols:
            return {}
        raw = self._yf.download(
            symbols, period="1d", interval="1m", prepost=False, progress=False,
            auto_adjust=False, group_by="ticker", threads=True,
        )
        out: dict[str, Quote] = {}
        for sym in symbols:
            try:
                frame = raw[sym] if isinstance(raw.columns, pd.MultiIndex) else raw
                close = frame["Close"].dropna()
            except KeyError:
                continue
            if close.empty:
                continue
            idx = close.index
            idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
            close.index = idx
            # Yahoo indexes bars by their start; a bar is complete one minute after its start.
            complete = close[close.index + pd.Timedelta(minutes=1) <= pd.Timestamp(now)]
            if complete.empty:
                continue
            end = (complete.index[-1] + pd.Timedelta(minutes=1)).to_pydatetime()
            price = float(complete.iloc[-1])
            if price > 0:
                out[sym] = Quote(sym, price, end.astimezone(timezone.utc))
        return out

    def daily_bars(self, symbol: str, days: int) -> pd.DataFrame:
        frame = self._yf.Ticker(symbol).history(period=f"{max(days * 2, 10)}d", interval="1d", auto_adjust=False)
        return frame.tail(days)

    def profile(self, symbol: str) -> Profile:
        if symbol in self._profiles:
            return self._profiles[symbol]
        ticker = self._yf.Ticker(symbol)
        sector = None
        try:
            sector = (ticker.info or {}).get("sector")
        except Exception as exc:  # Yahoo info endpoint is flaky; sector then comes from the analyst
            log.warning("sector lookup failed for %s: %s", symbol, exc)
        bars = self.daily_bars(symbol, 20)
        adv = float((bars["Close"] * bars["Volume"]).mean()) if not bars.empty else None
        last_close = float(bars["Close"].iloc[-1]) if not bars.empty else None
        next_earnings = None
        try:
            cal = ticker.calendar or {}
            dates = [d for d in cal.get("Earnings Date", []) if isinstance(d, date)]
            today = datetime.now(timezone.utc).date()
            future = sorted(d for d in dates if d >= today - timedelta(days=1))
            next_earnings = future[0] if future else None
        except Exception as exc:
            log.warning("earnings lookup failed for %s: %s", symbol, exc)
        prof = Profile(symbol, sector, adv, last_close, next_earnings)
        self._profiles[symbol] = prof
        return prof


class FakeData:
    """Deterministic data for tests and offline runs."""

    def __init__(self, prices: dict[str, float] | None = None, profiles: dict[str, Profile] | None = None) -> None:
        self.prices = dict(prices or {})
        self.profiles = dict(profiles or {})
        self.ts: datetime | None = None

    def quotes(self, symbols: list[str], now: datetime) -> dict[str, Quote]:
        stamp = self.ts or now
        return {s: Quote(s, self.prices[s], stamp) for s in symbols if s in self.prices}

    def profile(self, symbol: str) -> Profile:
        return self.profiles.get(symbol) or Profile(symbol, "Technology", 1e9, self.prices.get(symbol), None)

    def daily_bars(self, symbol: str, days: int) -> pd.DataFrame:
        return pd.DataFrame()
