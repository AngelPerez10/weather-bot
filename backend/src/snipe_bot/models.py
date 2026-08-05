from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal


@dataclass
class Fill:
    market_id: str
    token_id: str
    outcome: str
    price: float
    shares: float
    notional_usd: float
    fee_usd: float
    ts: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Fill:
        return cls(**data)


@dataclass
class Position:
    market_id: str
    token_id: str
    outcome: str
    title: str
    category: str
    shares: float
    avg_price: float
    cost_basis_usd: float
    fees_usd: float
    fills: list[Fill] = field(default_factory=list)
    opened_ts: int = 0
    status: Literal["open", "closed"] = "open"
    mark: float | None = None
    # Persisting the event slug lets settlement resolve the exact nested
    # Gamma event even when `/markets?condition_ids=` is eventually
    # consistent (which is common for short-lived sports windows).
    event_slug: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "fills": [fill.to_dict() for fill in self.fills],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Position:
        fills = [Fill.from_dict(fill) for fill in data.get("fills", [])]
        payload = {key: value for key, value in data.items() if key != "fills"}
        return cls(**payload, fills=fills)


@dataclass
class ClosedTrip:
    market_id: str
    token_id: str
    outcome: str
    title: str
    category: str
    shares: float
    entry_avg: float
    exit_price: float
    pnl: float
    # A flat settlement is kept in history but excluded from wins/losses.
    result: Literal["win", "loss", "flat"]
    opened_ts: int
    closed_ts: int
    fees_usd: float
    exit_role: str = "redeem"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClosedTrip:
        return cls(**data)


@dataclass
class SignalRow:
    market_id: str
    title: str
    outcome: str
    category: str
    ask: float
    size_usd: float
    qualified: bool
    ts: int
    external_direction: str | None = None
    external_return_bps: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SignalRow:
        return cls(**data)
