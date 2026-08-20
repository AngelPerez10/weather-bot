from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx


@dataclass(frozen=True)
class MarketResolution:
    """Authoritative Gamma settlement snapshot for one market."""

    market_id: str
    closed: bool
    outcome_prices: dict[str, Decimal]
    resolved: bool
    fetched_at: datetime


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


class GammaClient:
    """Public Gamma API client with bounded pagination and explicit timeouts."""

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float,
        *,
        tag_slug: str = "weather",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._tag_slug = tag_slug
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=timeout_seconds, transport=transport
        )

    async def iter_active_events(
        self, page_size: int = 500
    ) -> AsyncIterator[dict[str, Any]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, str | int] = {
                "active": "true",
                "closed": "false",
                "limit": page_size,
                "tag_slug": self._tag_slug,
            }
            if cursor is not None:
                params["after_cursor"] = cursor
            response = await self._client.get(
                "/events/keyset",
                params=params,
            )
            response.raise_for_status()
            payload: dict[str, Any] = response.json()
            items = payload.get("events")
            if not isinstance(items, list):
                raise TypeError("Gamma keyset response does not contain an events list")
            if not items:
                return
            for item in items:
                if not isinstance(item, dict):
                    raise TypeError("Gamma keyset response contains a non-object event")
                yield item
            next_cursor = payload.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                return
            if next_cursor in seen_cursors:
                raise ValueError("Gamma keyset pagination repeated a cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    async def get_market_resolution(self, market_id: str) -> MarketResolution:
        """Fetch one market even after it leaves active discovery.

        Gamma maps ``outcomes`` and ``outcomePrices`` by array index. A market
        is considered resolved only when it is closed and exactly one outcome
        is at least 0.999 while every other outcome is at most 0.001. This
        deliberately fails closed during provisional or ambiguous resolution.
        """

        response = await self._client.get(f"/markets/{market_id}")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Gamma market response is not an object")
        labels = _json_list(payload.get("outcomes"))
        raw_prices = _json_list(payload.get("outcomePrices"))
        prices: dict[str, Decimal] = {}
        if labels and len(labels) == len(raw_prices):
            for label, raw_price in zip(labels, raw_prices, strict=True):
                try:
                    price = Decimal(str(raw_price))
                except (InvalidOperation, ValueError):
                    prices = {}
                    break
                if price < 0 or price > 1:
                    prices = {}
                    break
                prices[str(label).casefold()] = price
        winners = [price for price in prices.values() if price >= Decimal("0.999")]
        losers = [price for price in prices.values() if price <= Decimal("0.001")]
        closed = payload.get("closed") is True
        return MarketResolution(
            market_id=str(payload.get("id") or market_id),
            closed=closed,
            outcome_prices=prices,
            resolved=bool(
                closed
                and len(prices) >= 2
                and len(winners) == 1
                and len(losers) == len(prices) - 1
            ),
            fetched_at=datetime.now(UTC),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
