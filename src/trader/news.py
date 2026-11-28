"""Headlines for held stocks, and a cheap first-pass judgement of whether any of them matter.

Sources: Yahoo Finance RSS (per ticker) and Google News RSS. Every headline is remembered in
news_seen so each one is judged once. The judgement is done by a small model (Claude Haiku) with
no tools; only when it says a headline is material does the full analyst wake up.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .db import iso

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (X11; Linux) alex-trader-research"
CLAUDE = os.environ.get("TRADER_CLAUDE_BIN", "claude")
# Pinned after a comparison on 2026-10-11 (DOJ probe, CFO exit, pure noise; 3 runs each): low and medium
# were 9/9 correct, high raised a false alarm on pure noise. Medium: same accuracy, a bit more care.
TRIAGE_EFFORT: str | None = "medium"


@dataclass(frozen=True)
class Headline:
    symbol: str
    title: str
    link: str
    source: str
    published: datetime | None

    @property
    def key(self) -> str:
        norm = re.sub(r"\W+", " ", self.title.lower()).strip()
        return hashlib.sha256(norm.encode()).hexdigest()[:24]


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8", "replace")


def _parse_rss(xml: str, symbol: str, default_source: str) -> list[Headline]:
    out = []
    for item in ET.fromstring(xml).iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        pub = item.findtext("pubDate")
        try:
            published = parsedate_to_datetime(pub).astimezone(timezone.utc) if pub else None
        except (TypeError, ValueError):
            published = None
        source = (item.findtext("source") or default_source).strip()
        out.append(Headline(symbol, title, link, source, published))
    return out


def fetch(symbol: str, company: str | None = None) -> list[Headline]:
    items: list[Headline] = []
    try:
        items += _parse_rss(_get(
            f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(symbol)}&region=US&lang=en-US"
        ), symbol, "Yahoo Finance")
    except Exception as exc:
        log.warning("yahoo rss failed for %s: %s", symbol, exc)
    query = f'"{company}" OR {symbol} stock' if company else f"{symbol} stock"
    try:
        items += _parse_rss(_get(
            "https://news.google.com/rss/search?" + urllib.parse.urlencode(
                {"q": f"{query} when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
        ), symbol, "Google News")
    except Exception as exc:
        log.warning("google rss failed for %s: %s", symbol, exc)
    return items


def remember_new(conn: sqlite3.Connection, items: list[Headline], now: datetime,
                 max_age: timedelta = timedelta(hours=18)) -> list[Headline]:
    """Store headlines; return only those not seen before and recent enough to matter."""
    fresh = []
    for h in items:
        if h.published and now - h.published > max_age:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO news_seen (ts, symbol, key, title, link, source, published) VALUES (?,?,?,?,?,?,?)",
            (iso(now), h.symbol, h.key, h.title[:500], h.link[:1000], h.source[:100],
             iso(h.published) if h.published else None),
        )
        if cur.rowcount:
            fresh.append(h)
    return fresh


TRIAGE_PROMPT = """Ты фильтр новостей для портфельного управляющего. По акции {symbol} у нас открыта позиция.
Тезис позиции: {thesis}
Тезис ошибочен, если: {invalidation}

Новые заголовки (номер. источник: заголовок):
{items}

Материальная новость — та, что может изменить тезис или цену сильнее обычного дневного шума:
отчётность и прогнозы, решения регуляторов, сделки M&A, суды, смена руководства, крупные контракты,
понижение/повышение рейтинга крупным банком, проблемы с продуктом, события, прямо названные в тезисе.
НЕ материальны: обзоры «какие акции купить», пересказы движения цены, общие статьи о рынке,
статьи про другие компании, где эта упомянута вскользь.

Ответь строго одним JSON без пояснений:
{{"material": true|false, "items": [номера материальных], "summary": "одно предложение по-русски, что случилось"}}"""


def triage(symbol: str, thesis: str, invalidation: str, items: list[Headline], timeout: int = 120,
           effort: str | None = TRIAGE_EFFORT) -> dict:
    listing = "\n".join(f"{i + 1}. {h.source}: {h.title}" for i, h in enumerate(items[:40]))
    prompt = TRIAGE_PROMPT.format(symbol=symbol, thesis=thesis or "—", invalidation=invalidation or "—", items=listing)
    proc = subprocess.run(
        [CLAUDE, "-p", prompt, "--model", "haiku", "--restricted", "--strict-mcp-config", "--tools", "",
         "--no-session-persistence", "--output-format", "json", *(["--effort", effort] if effort else [])],
        capture_output=True, text=True, timeout=timeout, cwd="/tmp", stdin=subprocess.DEVNULL,
    )
    meta = json.loads(proc.stdout)
    text = meta.get("result", "")
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"triage returned no JSON: {text[:200]}")
    verdict = json.loads(match.group(0))
    picked = [items[i - 1] for i in verdict.get("items", []) if isinstance(i, int) and 0 < i <= len(items)]
    return {
        "material": bool(verdict.get("material")) and bool(picked),
        "summary": str(verdict.get("summary", ""))[:500],
        "headlines": [{"title": h.title, "link": h.link, "source": h.source} for h in picked],
        "cost_usd": meta.get("total_cost_usd"),
        "thinking_tokens": sum((m.get("thinkingTokens") or 0) for m in (meta.get("modelUsage") or {}).values()),
        "seconds": round((meta.get("duration_ms") or 0) / 1000, 1),
    }


def check_positions(conn: sqlite3.Connection, now: datetime, judge=triage, fetcher=fetch) -> list[dict]:
    """Fetch, dedupe and judge headlines for every held stock. Material ones become `news_material` events."""
    from zoneinfo import ZoneInfo

    from .db import log_event, transaction
    from .portfolio import load_account

    session = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    morning = conn.execute(
        "SELECT ts FROM events WHERE kind = 'analyst_started' AND json_extract(payload,'$.run_id') = ?",
        (f"{session}-morning",)).fetchone()
    results = []
    for sym, pos in sorted(load_account(conn).positions.items()):
        # the morning analyst already read everything published before it started
        cutoffs = [now - timedelta(hours=18)]
        if morning:
            cutoffs.append(datetime.fromisoformat(morning["ts"]))
        if pos.opened_ts:
            cutoffs.append(datetime.fromisoformat(pos.opened_ts))
        cutoff = max(cutoffs)
        with transaction(conn):
            fresh = remember_new(conn, fetcher(sym), now)
        fresh = [h for h in fresh if h.published and h.published >= cutoff]
        if not fresh:
            results.append({"symbol": sym, "new": 0})
            continue
        row = conn.execute(
            "SELECT body FROM decisions WHERE symbol = ? AND action = 'BUY' AND status = 'APPROVED' ORDER BY id DESC LIMIT 1",
            (sym,)).fetchone()
        body = json.loads(row["body"]) if row else {}
        try:
            verdict = judge(sym, body.get("thesis", ""), body.get("invalidation", ""), fresh)
        except Exception as exc:
            log.warning("triage failed for %s: %s", sym, exc)
            results.append({"symbol": sym, "new": len(fresh), "error": str(exc)[:300]})
            continue
        with transaction(conn):
            log_event(conn, "news_checked", {"symbol": sym, "new": len(fresh), "material": verdict["material"],
                                             "summary": verdict["summary"], "cost_usd": verdict.get("cost_usd")}, now)
            if verdict["material"]:
                log_event(conn, "news_material", {"session": session, "symbol": sym, "summary": verdict["summary"],
                                                  "headlines": verdict["headlines"]}, now)
        results.append({"symbol": sym, "new": len(fresh), **verdict})
    return results
