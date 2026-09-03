from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from time import perf_counter
from typing import Any

import httpx

from .order_book import LocalOrderBook


logger = logging.getLogger(__name__)

# Bounded window so the percentiles describe current health rather than the
# whole run.
_LATENCY_WINDOW = 500


class ClobMarketDataClient:
    """Unauthenticated CLOB market-data client; it has no order endpoint."""

    def __init__(self, base_url: str, timeout_seconds: float) -> None:
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)
        # Polymarket rate-limits by THROTTLING, not rejecting: past the limit
        # Cloudflare queues the request and adds latency instead of returning
        # 429, and the eventual 429 carries no Retry-After or X-RateLimit
        # headers. A rate problem therefore shows up as silent slowness and
        # never as an error, so error counters cannot detect it -- only the
        # latency distribution can. This matters most in live, where a queued
        # order is a missed fill rather than a logged failure.
        self._request_latencies_ms: list[float] = []
        self._request_count = 0
        self._throttled_count = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    def _record_latency(self, elapsed_ms: float) -> None:
        self._request_count += 1
        self._request_latencies_ms.append(elapsed_ms)
        if len(self._request_latencies_ms) > _LATENCY_WINDOW:
            del self._request_latencies_ms[:-_LATENCY_WINDOW]

    async def _timed_post(self, path: str, payload: Any) -> httpx.Response:
        started = perf_counter()
        try:
            response = await self._client.post(path, json=payload)
        except Exception:
            # A timeout is itself a latency signal; record it before it
            # propagates so a throttled endpoint cannot hide behind failures.
            self._record_latency((perf_counter() - started) * 1000)
            raise
        self._record_latency((perf_counter() - started) * 1000)
        if response.status_code == 429:
            self._throttled_count += 1
        return response

    @property
    def latency_stats(self) -> dict[str, float | int | None]:
        """Latency percentiles for the recent request window.

        Rising p95 with a flat error count is the signature of Cloudflare
        queueing us, which is the only way throttling becomes visible.
        """

        samples = sorted(self._request_latencies_ms)

        def percentile(fraction: float) -> float | None:
            if not samples:
                return None
            index = min(len(samples) - 1, round((len(samples) - 1) * fraction))
            return samples[index]

        return {
            "requests": self._request_count,
            "throttled": self._throttled_count,
            "samples": len(samples),
            "p50_ms": percentile(0.50),
            "p95_ms": percentile(0.95),
            "max_ms": max(samples, default=None),
        }

    async def books(self, token_ids: Iterable[str]) -> dict[str, LocalOrderBook]:
        ids = list(dict.fromkeys(token_ids))
        results: dict[str, LocalOrderBook] = {}
        batches = [ids[offset : offset + 100] for offset in range(0, len(ids), 100)]
        responses = await asyncio.gather(
            *(
                self._timed_post(
                    "/books",
                    [{"token_id": token_id} for token_id in batch],
                )
                for batch in batches
            ),
            return_exceptions=True,
        )
        failures: list[Exception] = []
        for batch, response in zip(batches, responses, strict=True):
            if isinstance(response, BaseException):
                # gather(return_exceptions=True) also hands back CancelledError
                # and KeyboardInterrupt, which are not failures of this batch
                # and must not be swallowed into `failures` -- shutdown has to
                # keep propagating.
                if not isinstance(response, Exception):
                    raise response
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
