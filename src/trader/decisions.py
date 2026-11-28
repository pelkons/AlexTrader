"""The analyst's output format.

The analyst (Claude) writes one JSON document per run. It is validated strictly here before
anything else looks at it: unknown fields, missing theses or inconsistent prices are errors.
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,9}$")]
Conviction = Literal["high", "medium", "low"]
Url = Annotated[str, Field(pattern=r"^https?://\S+$")]
Sources = Annotated[list[Url], Field(min_length=1, description="Links that back the key facts of the thesis")]


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Buy(_Base):
    action: Literal["BUY"]
    symbol: Symbol
    entry_type: Literal["MARKET", "LIMIT"]
    limit_price: float | None = Field(None, gt=0, description="Required for LIMIT")
    stop: float = Field(gt=0, description="Price where the thesis is wrong")
    target: float | None = Field(None, gt=0)
    trail_pct: float | None = Field(None, gt=0, le=50, description="Trailing stop distance below the high, %")
    trail_after: float | None = Field(None, gt=0, description="Trailing starts once price reaches this level")
    horizon_days: int = Field(ge=1, le=120)
    conviction: Conviction
    sector: str = Field(min_length=2)
    thesis: str = Field(min_length=40, description="Why this stock, why now")
    catalyst: str = Field(min_length=5)
    invalidation: str = Field(min_length=10, description="What would prove the thesis wrong")
    risks: str = Field(min_length=10)
    sources: Sources

    @model_validator(mode="after")
    def _prices(self) -> "Buy":
        if self.entry_type == "LIMIT" and self.limit_price is None:
            raise ValueError("LIMIT entry needs limit_price")
        if self.entry_type == "MARKET" and self.limit_price is not None:
            raise ValueError("MARKET entry must not have limit_price")
        if self.trail_after is not None and self.trail_pct is None:
            raise ValueError("trail_after needs trail_pct")
        ref = self.limit_price
        if ref is not None:
            if self.stop >= ref:
                raise ValueError("stop must be below the entry price")
            if self.target is not None and self.target <= ref:
                raise ValueError("target must be above the entry price")
        return self


class Add(_Base):
    """Buy more of a stock already held. The stop applies to the whole position afterwards."""

    action: Literal["ADD"]
    symbol: Symbol
    entry_type: Literal["MARKET", "LIMIT"]
    limit_price: float | None = Field(None, gt=0)
    stop: float = Field(gt=0, description="New stop for the whole position; can only move up")
    target: float | None = Field(None, gt=0)
    conviction: Conviction
    reason: str = Field(min_length=40, description="What changed since the first entry, why add now")
    sources: Sources

    @model_validator(mode="after")
    def _prices(self) -> "Add":
        if self.entry_type == "LIMIT" and self.limit_price is None:
            raise ValueError("LIMIT entry needs limit_price")
        if self.entry_type == "MARKET" and self.limit_price is not None:
            raise ValueError("MARKET entry must not have limit_price")
        if self.limit_price is not None and self.stop >= self.limit_price:
            raise ValueError("stop must be below the entry price")
        return self


class Sell(_Base):
    action: Literal["SELL"]
    symbol: Symbol
    fraction: float = Field(1.0, gt=0, le=1, description="Share of the position to sell")
    reason: str = Field(min_length=20)


class Hold(_Base):
    action: Literal["HOLD"]
    symbol: Symbol
    note: str = Field(min_length=10, description="Is the thesis still intact and why")
    new_stop: float | None = Field(None, gt=0)
    new_target: float | None = Field(None, gt=0)
    new_trail_pct: float | None = Field(None, gt=0, le=50)
    new_trail_after: float | None = Field(None, gt=0)

    @model_validator(mode="after")
    def _trail(self) -> "Hold":
        if self.new_trail_after is not None and self.new_trail_pct is None:
            raise ValueError("new_trail_after needs new_trail_pct")
        return self

    @property
    def changes_protection(self) -> bool:
        return any(v is not None for v in (self.new_stop, self.new_target, self.new_trail_pct))


Decision = Annotated[Union[Buy, Add, Sell, Hold], Field(discriminator="action")]


class AnalystReport(_Base):
    run_id: str = Field(min_length=3)
    market_view: str = Field(min_length=40, description="What is happening in the market today")
    decisions: list[Decision]
    watchlist: list[str] = Field(default_factory=list, description="Ideas not ready yet, with a note")

    @model_validator(mode="after")
    def _unique(self) -> "AnalystReport":
        seen: set[str] = set()
        for d in self.decisions:
            if d.symbol in seen:
                raise ValueError(f"more than one decision for {d.symbol}")
            seen.add(d.symbol)
        return self
