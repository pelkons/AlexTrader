"""What the rest of the system needs from a broker. SimBroker now, IBKR later."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass(frozen=True)
class BracketRequest:
    symbol: str
    qty: float
    entry_type: Literal["MARKET", "LIMIT"]
    limit_price: float | None
    stop: float
    target: float | None
    trail_pct: float | None
    trail_after: float | None
    decision_id: int | None
    expires: datetime | None  # LIMIT entries are day orders


class Broker(Protocol):
    name: str

    def submit_bracket(self, req: BracketRequest, now: datetime) -> int:
        """Entry + protective stop (+ optional target) placed together. Returns the entry order id."""

    def submit_add(self, symbol: str, qty: float, entry_type: str, limit_price: float | None,
                   decision_id: int | None, expires: datetime | None, now: datetime) -> int:
        """Buy more of a held stock; on fill the existing stop/target grow to the new position size."""

    def submit_exit(self, symbol: str, qty: float, decision_id: int | None, now: datetime) -> int:
        """Market sell of `qty` shares; protective orders are resized or cancelled."""

    def modify_protection(self, symbol: str, stop: float | None, target: float | None, now: datetime,
                          trail_pct: float | None = None, trail_after: float | None = None) -> None:
        """Move the working stop and/or target, or switch the stop to trailing, for a held position."""

    def cancel_open_entries(self, now: datetime, reason: str) -> int:
        """Cancel entries not yet filled. Returns how many were cancelled."""

    def sync(self, now: datetime) -> list[int]:
        """Bring local order/fill state up to date. Returns ids of fills recorded."""

    def close(self) -> None:
        """Release the broker connection, if any."""
