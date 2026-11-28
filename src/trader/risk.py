"""Deterministic risk engine.

It never invents trades. It takes the analyst's decisions and either sizes them within the user's
limits or rejects them with a reason a human can read. It is a pure function of its inputs so every
verdict can be reproduced from the journal.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from . import calendar
from .decisions import Add, AnalystReport, Buy, Hold, Sell
from .limits import Limits, Mode
from .marketdata import Profile, Quote
from .portfolio import Account

# room left for the entry price drifting up between decision and fill
ENTRY_SLIPPAGE_BUFFER = 0.005


@dataclass(frozen=True)
class OpenEntry:
    symbol: str
    qty: float
    reserve_price: float  # limit price, or last quote for market orders
    sector: str | None


@dataclass(frozen=True)
class Protection:
    stop: float | None
    target: float | None


@dataclass
class RiskInput:
    report: AnalystReport
    limits: Limits
    mode: Mode
    account: Account
    quotes: dict[str, Quote]
    profiles: dict[str, Profile]
    held_sectors: dict[str, str]
    protection: dict[str, Protection]
    open_entries: list[OpenEntry]
    day_start_equity: float
    peak_equity: float
    today: date
    minutes_since_open: float | None = None  # None: the market is closed (e.g. the analyst's preview)


@dataclass
class Verdict:
    decision: Buy | Sell | Hold
    approved: bool
    reason: str
    qty: float = 0.0
    notes: list[str] = field(default_factory=list)


def _pct(x: float) -> str:
    return f"{x:.2f}%"


def evaluate(inp: RiskInput) -> tuple[list[Verdict], dict]:
    lim = inp.limits
    acct = inp.account
    prices = {s: q.price for s, q in inp.quotes.items()}
    missing = [s for s in acct.positions if s not in prices]
    if missing:
        # Without a price for every holding equity is unknown; nothing new may be bought.
        equity = None
    else:
        equity = acct.equity(prices)

    state: dict = {"equity": equity, "buy_block": None}
    if inp.mode != "ACTIVE":
        state["buy_block"] = f"торговля в режиме {inp.mode}"
    elif equity is None:
        state["buy_block"] = f"нет цены для позиций: {', '.join(missing)}"
    else:
        day_loss = (1 - equity / inp.day_start_equity) * 100 if inp.day_start_equity > 0 else 0.0
        drawdown = (1 - equity / inp.peak_equity) * 100 if inp.peak_equity > 0 else 0.0
        state.update(day_loss_pct=day_loss, drawdown_pct=drawdown)
        if day_loss >= lim.daily_loss_stop_pct:
            state["buy_block"] = f"дневной убыток {_pct(day_loss)} ≥ лимита {_pct(lim.daily_loss_stop_pct)}"
        elif drawdown >= lim.drawdown_pause_pct:
            state["buy_block"] = f"просадка {_pct(drawdown)} ≥ порога паузы {_pct(lim.drawdown_pause_pct)}"
        elif inp.minutes_since_open is not None and inp.minutes_since_open < lim.no_buys_after_open_min:
            state["buy_block"] = f"первые {lim.no_buys_after_open_min} мин. после открытия покупок нет"

    reserved_cash = sum(e.qty * e.reserve_price * (1 + ENTRY_SLIPPAGE_BUFFER) for e in inp.open_entries)
    slots_used = len(set(acct.positions) | {e.symbol for e in inp.open_entries})
    sector_exposure: dict[str, float] = {}
    for sym, pos in acct.positions.items():
        sec = inp.held_sectors.get(sym, "Unknown")
        sector_exposure[sec] = sector_exposure.get(sec, 0.0) + pos.qty * prices.get(sym, pos.avg_cost)
    for e in inp.open_entries:
        sec = e.sector or "Unknown"
        sector_exposure[sec] = sector_exposure.get(sec, 0.0) + e.qty * e.reserve_price

    verdicts: list[Verdict] = []
    # Sells and holds first: they never need permission from the buy-side limits.
    ordered = sorted(inp.report.decisions, key=lambda d: 1 if d.action in ("BUY", "ADD") else 0)
    for d in ordered:
        if isinstance(d, Sell):
            verdicts.append(_sell(d, acct, lim.allow_fractional))
        elif isinstance(d, Hold):
            verdicts.append(_hold(d, acct, prices, inp.protection, lim))
        else:
            v = _buy(d, inp, equity, state, reserved_cash, slots_used, sector_exposure)
            if v.approved:
                ref = d.limit_price or prices[d.symbol]
                reserved_cash += v.qty * ref * (1 + ENTRY_SLIPPAGE_BUFFER)
                if isinstance(d, Buy):
                    slots_used += 1
                sec = _sector(d, inp)
                sector_exposure[sec] = sector_exposure.get(sec, 0.0) + v.qty * ref
            verdicts.append(v)
    return verdicts, state


def _sector(d: Buy | Add, inp: RiskInput) -> str:
    if isinstance(d, Add) and d.symbol in inp.held_sectors:
        return inp.held_sectors[d.symbol]
    prof = inp.profiles.get(d.symbol)
    return (prof.sector if prof and prof.sector else None) or getattr(d, "sector", None) or "Unknown"


def round_qty(qty: float, fractional: bool) -> float:
    """Round down to whole shares, or to 1/10 000 of a share when fractions are allowed."""
    if qty <= 0:
        return 0.0
    if not fractional:
        return float(math.floor(qty))
    return math.floor(qty * 10_000 + 1e-9) / 10_000


def _sell(d: Sell, acct: Account, fractional: bool) -> Verdict:
    pos = acct.positions.get(d.symbol)
    if pos is None:
        return Verdict(d, False, "позиции нет — продавать нечего")
    qty = pos.qty if d.fraction >= 1 else round_qty(pos.qty * d.fraction, fractional)
    if qty <= 0:
        return Verdict(d, False, "доля меньше одной акции (дробные выключены)")
    return Verdict(d, True, "продажа разрешена", qty=qty)


def _hold(d: Hold, acct: Account, prices: dict[str, float], protection: dict[str, Protection], lim: Limits) -> Verdict:
    if d.symbol not in acct.positions:
        return Verdict(d, False, "позиции нет")
    if not d.changes_protection:
        return Verdict(d, True, "держим без изменений")
    if d.new_trail_pct is not None and d.new_trail_pct > lim.max_stop_distance_pct:
        return Verdict(d, False, f"отступ трейлинга {d.new_trail_pct}% больше лимита {lim.max_stop_distance_pct}%")
    price = prices.get(d.symbol)
    if price is None:
        return Verdict(d, False, "нет цены — стоп и цель не меняю")
    current = protection.get(d.symbol, Protection(None, None))
    if d.new_stop is not None:
        if d.new_stop >= price:
            return Verdict(d, False, f"новый стоп {d.new_stop} не ниже цены {price:.2f} — для выхода нужен SELL")
        if current.stop is not None and d.new_stop < current.stop:
            return Verdict(d, False, f"стоп можно только поднимать: сейчас {current.stop}, предложено {d.new_stop}")
    if d.new_target is not None and d.new_target <= price:
        return Verdict(d, False, f"новая цель {d.new_target} не выше цены {price:.2f}")
    return Verdict(d, True, "изменение стопа/цели разрешено")


def _buy(d: Buy | Add, inp: RiskInput, equity: float | None, state: dict, reserved_cash: float,
         slots_used: int, sector_exposure: dict[str, float]) -> Verdict:
    lim = inp.limits
    if state["buy_block"]:
        return Verdict(d, False, f"покупки остановлены: {state['buy_block']}")
    assert equity is not None
    held = inp.account.positions.get(d.symbol)
    is_add = isinstance(d, Add)
    if held is not None and not is_add:
        return Verdict(d, False, "акция уже в портфеле — для докупки используйте ADD")
    if held is None and is_add:
        return Verdict(d, False, "позиции нет — для новой покупки используйте BUY")
    if any(e.symbol == d.symbol for e in inp.open_entries):
        return Verdict(d, False, "по акции уже есть неисполненная заявка")
    quote = inp.quotes.get(d.symbol)
    if quote is None:
        return Verdict(d, False, "нет актуальной цены")
    price = quote.price
    prof = inp.profiles.get(d.symbol)
    notes: list[str] = []
    if price < lim.min_price:
        return Verdict(d, False, f"цена {price:.2f} ниже минимума {lim.min_price}")
    if prof is None or prof.avg_dollar_volume is None:
        return Verdict(d, False, "нет данных об обороте — ликвидность не проверена")
    if prof.avg_dollar_volume < lim.min_avg_dollar_volume:
        return Verdict(d, False, f"оборот ${prof.avg_dollar_volume/1e6:.1f} млн/день ниже минимума")
    if prof.next_earnings is None:
        notes.append("дата отчёта неизвестна")
    elif lim.earnings_blackout_days > 0:
        if prof.next_earnings >= inp.today:
            sessions = calendar.sessions_between(inp.today, prof.next_earnings)
            if len(sessions) - 1 <= lim.earnings_blackout_days:
                return Verdict(d, False, f"отчёт компании {prof.next_earnings} — ближе {lim.earnings_blackout_days} торговых дней")

    ref = d.limit_price if d.entry_type == "LIMIT" else price
    if d.entry_type == "LIMIT" and d.limit_price < price * 0.5:
        return Verdict(d, False, "лимитная цена ниже половины рыночной — похоже на ошибку")
    if d.stop >= ref:
        return Verdict(d, False, f"стоп {d.stop} не ниже входа {ref:.2f}")
    stop_dist_pct = (ref - d.stop) / ref * 100
    if stop_dist_pct > lim.max_stop_distance_pct:
        return Verdict(d, False, f"стоп в {_pct(stop_dist_pct)} от входа — дальше лимита {_pct(lim.max_stop_distance_pct)}")
    if d.target is not None and d.target <= ref:
        return Verdict(d, False, "цель не выше входа")
    held_value = 0.0
    if is_add:
        if not lim.allow_average_down and ref < held.avg_cost:
            return Verdict(d, False, f"усреднение вниз запрещено: цена {ref:.2f} ниже средней {held.avg_cost:.2f}")
        current_stop = inp.protection.get(d.symbol, Protection(None, None)).stop
        if current_stop is not None and d.stop < current_stop:
            return Verdict(d, False, f"стоп можно только поднимать: сейчас {current_stop}, предложено {d.stop}")
        held_value = held.qty * price
    else:
        if d.trail_pct is not None and d.trail_pct > lim.max_stop_distance_pct:
            return Verdict(d, False, f"отступ трейлинга {d.trail_pct}% больше лимита {_pct(lim.max_stop_distance_pct)}")
        if d.trail_after is not None and d.trail_after <= ref:
            return Verdict(d, False, "уровень включения трейлинга не выше входа")
        if slots_used >= lim.max_positions:
            return Verdict(d, False, f"достигнут максимум позиций ({lim.max_positions})")

    entry_px = ref * (1 + ENTRY_SLIPPAGE_BUFFER)
    per_share_risk = entry_px - d.stop
    risk_budget = equity * lim.risk_per_trade_pct / 100 * lim.conviction_risk_multipliers[d.conviction]
    sector = _sector(d, inp)
    sector_room = equity * lim.max_sector_pct / 100 - sector_exposure.get(sector, 0.0)
    cash_room = inp.account.cash - reserved_cash
    frac = lim.allow_fractional
    caps = {
        "риск на сделку": round_qty(risk_budget / per_share_risk, frac),
        "размер позиции": round_qty(max(equity * lim.max_position_pct / 100 - held_value, 0) / entry_px, frac),
        f"сектор {sector}": round_qty(max(sector_room, 0) / entry_px, frac),
        "свободные деньги": round_qty(max(cash_room, 0) / entry_px, frac),
    }
    if not is_add:  # a new idea gets its target share of the account; ADD may grow up to the position cap
        caps["целевая доля"] = round_qty(equity * lim.position_weights[d.conviction] / 100 / entry_px, frac)
    binding = min(caps, key=caps.get)
    qty = caps[binding]
    if qty <= 0:
        return Verdict(d, False, f"не хватает даже на 1 акцию: ограничивает «{binding}»", notes=notes)
    if qty * ref < lim.min_order_value:
        return Verdict(d, False, f"покупка на ${qty * ref:.2f} меньше минимума ${lim.min_order_value:.0f} "
                                 f"(ограничивает «{binding}»)", notes=notes)
    notes.append(f"размер ограничен: {binding}")
    risk_pct = qty * per_share_risk / equity * 100
    return Verdict(d, True, f"{qty:g} акц., риск {_pct(risk_pct)} капитала", qty=qty, notes=notes)
