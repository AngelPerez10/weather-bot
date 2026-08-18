from __future__ import annotations

from decimal import Decimal
from typing import Protocol


class OrderBookFeed(Protocol):
    """Reserved for Phase 3; consumers must reconcile snapshots before deltas."""

    async def subscribe(self, token_ids: list[str]) -> None: ...

    async def best_bid_ask(
        self, token_id: str
    ) -> tuple[Decimal | None, Decimal | None]: ...
