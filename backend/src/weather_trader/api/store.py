from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec
from weather_trader.execution import ShadowProposal
from weather_trader.paper import (
    PaperAccount,
    PaperClosedTrade,
    PaperOrder,
    PaperPosition,
    PaperSignal,
)


@dataclass
class ReadModel:
    """Read-model port for the API; a persistent repository supplies it at deployment."""

    markets: dict[str, DiscoveredMarket] = field(default_factory=dict)
    specs: dict[str, ResolutionSpec] = field(default_factory=dict)
    shadow_proposals: dict[str, ShadowProposal] = field(default_factory=dict)
    paper_account: PaperAccount | None = None
    paper_orders: list[PaperOrder] = field(default_factory=list)
    paper_positions: list[PaperPosition] = field(default_factory=list)
    paper_trades: list[PaperClosedTrade] = field(default_factory=list)
    paper_signals: list[PaperSignal] = field(default_factory=list)

    def replace(self, rows: Sequence[tuple[DiscoveredMarket, ResolutionSpec]]) -> None:
        self.markets = {market.market_id: market for market, _ in rows}
        self.specs = {spec.market_id: spec for _, spec in rows}
