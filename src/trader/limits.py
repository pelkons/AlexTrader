"""User-controlled risk limits and the trading on/off switch.

Limits are versioned: every change is a new row in limits_history, the newest row is in force.
Only the user (through the site or CLI) changes them; the analyst only reads them.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .db import iso, log_event, transaction, utcnow

Mode = Literal["ACTIVE", "PAUSED", "KILLED"]


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    risk_per_trade_pct: float = Field(1.0, gt=0, le=5, description="Риск на сделку до стопа, % капитала")
    max_position_pct: float = Field(15.0, gt=0, le=100, description="Максимум в одной акции, % капитала")
    max_positions: int = Field(12, ge=1, le=50, description="Максимум позиций одновременно")
    max_free_cash: float = Field(10.0, ge=0, description="Свободные деньги: если больше — аналитик ищет ещё акции, $")
    max_sector_pct: float = Field(35.0, gt=0, le=100, description="Максимум в одном секторе, % капитала")
    daily_loss_stop_pct: float = Field(3.0, gt=0, le=50, description="Дневной убыток: новых покупок сегодня нет, %")
    drawdown_pause_pct: float = Field(10.0, gt=0, le=90, description="Просадка от пика: пауза новых покупок, %")
    drawdown_kill_pct: float = Field(15.0, gt=0, le=95, description="Просадка от пика: закрыть все позиции, %")
    min_price: float = Field(5.0, ge=0, description="Минимальная цена акции, $")
    min_avg_dollar_volume: float = Field(20_000_000, ge=0, description="Минимальный средний оборот за день, $")
    no_buys_after_open_min: int = Field(60, ge=0, le=300, description="Первые N минут после открытия биржи — никаких покупок")
    earnings_blackout_days: int = Field(2, ge=0, le=10, description="Не входить за N торговых дней до отчёта")
    max_stop_distance_pct: float = Field(25.0, gt=0, le=90, description="Стоп не дальше N% от входа (и отступ трейлинга)")
    allow_fractional: bool = Field(True, description="Разрешены дробные акции")
    allow_average_down: bool = Field(False, description="Разрешено докупать позицию ниже средней цены покупки")
    min_order_value: float = Field(25.0, ge=0, description="Минимальная сумма покупки, $")
    review_move_pct: float = Field(4.0, ge=1, le=30, description="Внеплановый разбор при движении позиции на N% от вчерашнего закрытия")
    max_intraday_reviews: int = Field(4, ge=0, le=20, description="Максимум внеплановых разборов в день (0 — выключены)")
    news_reviews: bool = Field(True, description="Внеплановый разбор при важной новости по позиции")
    conviction_risk_multipliers: dict[str, float] = Field(
        default_factory=lambda: {"high": 1.0, "medium": 1.0, "low": 1.0},  # conviction now sets position_weights
        description="Доля риска на сделку в зависимости от уверенности аналитика",
    )
    position_weights: dict[str, float] = Field(
        default_factory=lambda: {"high": 12.0, "medium": 10.0, "low": 7.0},
        description="Целевая доля позиции в зависимости от уверенности аналитика, % капитала",
    )

    @model_validator(mode="after")
    def _consistent(self) -> "Limits":
        if self.drawdown_pause_pct >= self.drawdown_kill_pct:
            raise ValueError("drawdown_pause_pct must be below drawdown_kill_pct")
        if set(self.conviction_risk_multipliers) != {"high", "medium", "low"}:
            raise ValueError("conviction_risk_multipliers needs exactly high/medium/low")
        if any(not 0 < v <= 1 for v in self.conviction_risk_multipliers.values()):
            raise ValueError("conviction multipliers must be in (0, 1]")
        if set(self.position_weights) != {"high", "medium", "low"}:
            raise ValueError("position_weights needs exactly high/medium/low")
        if any(not 0 < v <= self.max_position_pct for v in self.position_weights.values()):
            raise ValueError("position weights must be in (0, max_position_pct]")
        return self


def current_limits(conn: sqlite3.Connection) -> Limits:
    row = conn.execute("SELECT limits FROM limits_history ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        raise RuntimeError("No limits configured; run `trader init` first")
    return Limits.model_validate_json(row["limits"])


def set_limits(conn: sqlite3.Connection, limits: Limits, author: str, comment: str = "", ts: datetime | None = None) -> None:
    ts = ts or utcnow()
    with transaction(conn):
        conn.execute(
            "INSERT INTO limits_history (ts, author, comment, limits) VALUES (?, ?, ?, ?)",
            (iso(ts), author, comment, limits.model_dump_json()),
        )
        log_event(conn, "limits_changed", {"author": author, "comment": comment, "limits": limits.model_dump()}, ts)


def current_mode(conn: sqlite3.Connection) -> tuple[Mode, str]:
    row = conn.execute("SELECT mode, reason FROM control WHERE id = 1").fetchone()
    if row is None:
        return "PAUSED", "not initialized"
    return row["mode"], row["reason"]


def set_mode(conn: sqlite3.Connection, mode: Mode, reason: str, ts: datetime | None = None, *, in_tx: bool = False) -> None:
    ts = ts or utcnow()

    def _write() -> None:
        conn.execute(
            "INSERT INTO control (id, mode, reason, ts) VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET mode = excluded.mode, reason = excluded.reason, ts = excluded.ts",
            (mode, reason, iso(ts)),
        )
        log_event(conn, "mode_changed", {"mode": mode, "reason": reason}, ts)

    if in_tx:
        _write()
    else:
        with transaction(conn):
            _write()


def describe(limits: Limits) -> list[dict]:
    """Human-readable list for the site and the analyst prompt."""
    out = []
    for name, field in Limits.model_fields.items():
        out.append({"name": name, "label": field.description, "value": getattr(limits, name)})
    return out


def dumps(limits: Limits) -> str:
    return json.dumps(limits.model_dump(), ensure_ascii=False, indent=2)
