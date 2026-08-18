from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from .order_book import LocalOrderBook


logger = logging.getLogger(__name__)


class ClobMarketDataClient:
    """Unauthenticated CLOB market-data client; it has no order endpoint."""

    def __init__(self, base_url: str, timeout_seconds: float) -> None:
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def books(self, token_ids: Iterable[str]) -> dict[str, LocalOrderBook]:
        ids = list(dict.fromkeys(token_ids))
        results: dict[str, LocalOrderBook] = {}
        batches = [ids[offset : offset + 100] for offset in range(0, len(ids), 100)]
        responses = await asyncio.gather(
            *(
                self._client.post(
                    "/books",
                    json=[{"token_id": token_id} for token_id in batch],
                )
                for batch in batches
            ),
            return_exceptions=True,
        )
        failures: list[Exception] = []
        for batch, response in zip(batches, responses, strict=True):
            if isinstance(response, Exception):
                failures.append(response)
                logger.warning(
                    "CLOB book batch failed tokens=%d error=%s",
                    len(batch),
                    type(response).__name__,
                )
                continue
            try:
                response.raise_for_status()
                payload: Any = response.json()
            except Exception as exc:
                failures.append(exc)
                logger.warning(
                    "CLOB book batch rejected tokens=%d error=%s",
                    len(batch),
                    type(exc).__name__,
                )
                continue
            if not isinstance(payload, list):
                failures.append(TypeError("CLOB /books returned a non-list payload"))
                continue
            for raw in payload:
                if not isinstance(raw, dict) or not raw.get("asset_id"):
                    continue
                book = LocalOrderBook(token_id=str(raw["asset_id"]))
                book.apply(
                    {
                        "event_type": "book",
                        "asset_id": str(raw["asset_id"]),
                        "bids": raw.get("bids", []),
                        "asks": raw.get("asks", []),
                        "hash": raw.get("hash"),
                        "timestamp": raw.get("timestamp"),
                    }
                )
                book.tick_size = self._decimal(
                    raw.get("tick_size"), Decimal("0.01")
                ) or Decimal("0.01")
                book.min_order_size = self._decimal(
                    raw.get("min_order_size"), Decimal(5)
                ) or Decimal(5)
                book.last_trade_price = self._decimal(raw.get("last_trade_price"), None)
                results[book.token_id] = book
        if failures and not results:
            raise failures[0]
        if failures:
            logger.warning(
                "CLOB reconciliation continued with partial data failed_batches=%d "
                "successful_books=%d",
                len(failures),
                len(results),
            )
        return results

    @staticmethod
    def _decimal(value: Any, fallback: Decimal | None) -> Decimal | None:
        try:
            return Decimal(str(value)) if value is not None else fallback
        except (InvalidOperation, ValueError):
            return fallback
