"""Evening output: a post-mortem for every closed trade, and (weekly) a rewritten playbook."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TradeReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,9}$")
    closed_ts: str = Field(description="closed_ts of the trade exactly as given in closed_trades.md")
    thesis_verdict: Literal["верный", "частично верный", "ошибочный", "не успел проявиться"]
    what_happened: str = Field(min_length=40, description="What the price and the news actually did")
    execution: str = Field(min_length=20, description="Entry, stop, target, sizing, exit: what was good or bad")
    missed: str = Field(min_length=10, description="What the analyst missed or got wrong")
    lesson: str = Field(min_length=20, description="One concrete lesson for future decisions")


class EveningReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    reviews: list[TradeReview]
    playbook_updated: bool
    summary: str = Field(min_length=20, description="Short summary of the day for the user, in Russian")
