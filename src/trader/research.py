"""Read-only research helpers for the analyst: facts and numbers, never decisions.

Exposed as `trader research ...`. News and filings the analyst reads on the web itself.
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

INDEXES = {"SPY": "S&P 500", "QQQ": "Nasdaq 100", "IWM": "Russell 2000", "^VIX": "VIX", "^TNX": "10Y yield ×10"}
SECTORS = {
    "XLK": "Technology", "XLC": "Communication Services", "XLY": "Consumer Cyclical", "XLP": "Consumer Defensive",
    "XLE": "Energy", "XLF": "Financial Services", "XLV": "Healthcare", "XLI": "Industrials",
    "XLB": "Basic Materials", "XLRE": "Real Estate", "XLU": "Utilities", "SMH": "Semiconductors",
}
SCREENS = ["day_gainers", "day_losers", "most_actives", "growth_technology_stocks", "undervalued_growth_stocks",
           "aggressive_small_caps", "small_cap_gainers", "undervalued_large_caps"]


def _yf():
    import yfinance

    return yfinance


def _chg(close: pd.Series, n: int) -> float | None:
    if len(close) <= n:
        return None
    return round(float(close.iloc[-1] / close.iloc[-1 - n] - 1) * 100, 2)


def _history(symbols: list[str], period: str = "1y") -> dict[str, pd.DataFrame]:
    raw = _yf().download(symbols, period=period, interval="1d", auto_adjust=False, progress=False,
                         group_by="ticker", threads=True)
    out = {}
    for s in symbols:
        try:
            frame = raw[s] if isinstance(raw.columns, pd.MultiIndex) else raw
            frame = frame.dropna(subset=["Close"])
        except KeyError:
            continue
        if not frame.empty:
            out[s] = frame
    return out


def market() -> dict[str, Any]:
    hist = _history(list(INDEXES) + list(SECTORS), "6mo")
    def row(sym, name):
        h = hist.get(sym)
        if h is None:
            return {"symbol": sym, "name": name, "error": "no data"}
        c = h["Close"]
        return {"symbol": sym, "name": name, "date": str(c.index[-1].date()), "close": round(float(c.iloc[-1]), 2),
                "chg_1d_pct": _chg(c, 1), "chg_5d_pct": _chg(c, 5), "chg_1m_pct": _chg(c, 21), "chg_3m_pct": _chg(c, 63),
                "above_sma50": bool(c.iloc[-1] > c.tail(50).mean()) if len(c) >= 50 else None}
    sectors = sorted((row(s, n) for s, n in SECTORS.items()), key=lambda r: -(r.get("chg_1m_pct") or -999))
    return {"indexes": [row(s, n) for s, n in INDEXES.items()], "sectors_by_1m": sectors}


def stock(symbols: list[str]) -> list[dict[str, Any]]:
    symbols = [s.upper() for s in symbols]
    hist = _history(symbols + ["SPY"], "2y")
    spy = hist.get("SPY")
    out = []
    for s in symbols:
        h = hist.get(s)
        if h is None:
            out.append({"symbol": s, "error": "no price data"})
            continue
        c, hi, lo, v = h["Close"], h["High"], h["Low"], h["Volume"]
        last = float(c.iloc[-1])
        tr = pd.concat([hi - lo, (hi - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1)
        atr = float(tr.tail(14).mean())
        year = c.tail(252)
        d: dict[str, Any] = {
            "symbol": s, "date": str(c.index[-1].date()), "close": round(last, 2),
            "chg_pct": {"1d": _chg(c, 1), "5d": _chg(c, 5), "1m": _chg(c, 21), "3m": _chg(c, 63), "6m": _chg(c, 126), "1y": _chg(c, 252)},
            "sma": {n: round(float(c.tail(n).mean()), 2) for n in (20, 50, 200) if len(c) >= n},
            "high_52w": round(float(year.max()), 2), "low_52w": round(float(year.min()), 2),
            "from_52w_high_pct": round((last / float(year.max()) - 1) * 100, 2),
            "atr14": round(atr, 2), "atr14_pct": round(atr / last * 100, 2),
            "avg_dollar_volume_20d_musd": round(float((c * v).tail(20).mean()) / 1e6, 1),
            "volume_vs_50d": round(float(v.iloc[-1] / v.tail(50).mean()), 2) if v.tail(50).mean() else None,
            "recent_closes": [round(float(x), 2) for x in c.tail(10)],
        }
        if spy is not None and len(c) > 63 and len(spy) > 63:
            d["rs_vs_spy_3m_pct"] = round((_chg(c, 63) or 0) - (_chg(spy["Close"], 63) or 0), 2)
        try:
            t = _yf().Ticker(s)
            info = t.info or {}
            d["company"] = {k: info.get(k) for k in (
                "longName", "sector", "industry", "marketCap", "trailingPE", "forwardPE", "pegRatio",
                "revenueGrowth", "earningsGrowth", "grossMargins", "operatingMargins", "debtToEquity",
                "freeCashflow", "shortPercentOfFloat", "recommendationKey", "numberOfAnalystOpinions",
                "targetMeanPrice", "beta")}
            cal = t.calendar or {}
            d["next_earnings"] = [str(x) for x in cal.get("Earnings Date", [])]
        except Exception as exc:  # fundamentals are a bonus; prices above are what matters
            d["company_error"] = str(exc)[:200]
        out.append(_clean(d))
    return out


def screen(name: str, count: int = 25) -> list[dict[str, Any]]:
    if name not in SCREENS:
        raise ValueError(f"unknown screen {name}; choose from {', '.join(SCREENS)}")
    res = _yf().screen(name, count=count)
    keys = ("symbol", "shortName", "regularMarketPrice", "regularMarketChangePercent", "regularMarketVolume",
            "averageDailyVolume3Month", "marketCap", "fiftyTwoWeekHigh", "fiftyTwoWeekLow", "trailingPE")
    return [_clean({k: q.get(k) for k in keys}) for q in res.get("quotes", [])]


def _clean(obj):
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    if isinstance(obj, float):
        return None if math.isnan(obj) or math.isinf(obj) else round(obj, 4)
    return obj
