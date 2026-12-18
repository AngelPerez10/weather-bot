from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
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


def parse_market_resolution(payload: Mapping[str, object], market_id: str = "") -> MarketResolution:
    reported_id = str(payload.get("id") or market_id)
    labels = _json_list(payload.get("outcomes"))
    raw_prices = _json_list(payload.get("outcomePrices"))
    prices: dict[str, Decimal] = {}
    if len(labels) == len(raw_prices):
        for label, raw_price in zip(labels, raw_prices, strict=True):
            key = label.strip().casefold() if isinstance(label, str) else ""
            try:
                price = Decimal(str(raw_price))
            except (InvalidOperation, ValueError):
                price = Decimal("NaN")
            if not key or key in prices or not price.is_finite() or not 0 <= price <= 1:
                prices.clear()
                break
            prices[key] = price
    winners = sum(price >= Decimal("0.999") for price in prices.values())
    losers = sum(price <= Decimal("0.001") for price in prices.values())
    closed = payload.get("closed") is True and (not market_id or market_id == reported_id)
    status = str(payload.get("umaResolutionStatus") or "").strip().casefold()
    return MarketResolution(
        market_id=reported_id,
        closed=closed,
        outcome_prices=prices,
        resolved=bool(
            closed and status in {"", "resolved"} and len(prices) >= 2
            and winners == 1 and losers == len(prices) - 1
        ),
        fetched_at=datetime.now(UTC),
    )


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

    async def _page(
        self, limit: int, **options: str
    ) -> tuple[list[dict[str, Any]], str | None]:
        params: dict[str, str | int] = {
            "active": "true",
            "closed": "false",
            "limit": limit,
            "tag_slug": self._tag_slug,
            **options,
        }
        response = await self._client.get("/events/keyset", params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            raise TypeError("Gamma keyset response does not contain an events list")
        items = payload["events"]
        if not all(isinstance(item, dict) for item in items):
            raise TypeError("Gamma keyset response contains a non-object event")
        cursor = payload.get("next_cursor")
        return items, cursor if isinstance(cursor, str) and cursor else None

    async def recent_events(self, limit: int) -> list[dict[str, Any]]:
        """One bounded, newest-first page. Never use it to remove a market."""
        items, _ = await self._page(limit, order="id", ascending="false")
        return items

    async def iter_active_events(
        self, page_size: int = 500
    ) -> AsyncIterator[dict[str, Any]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            options = {"after_cursor": cursor} if cursor is not None else {}
            items, next_cursor = await self._page(page_size, **options)
            if not items:
                return
            for item in items:
                yield item
            if not next_cursor:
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
        return parse_market_resolution(payload, market_id)

    async def aclose(self) -> None:
        await self._client.aclose()
