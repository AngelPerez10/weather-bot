from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx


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

    async def aclose(self) -> None:
        await self._client.aclose()
