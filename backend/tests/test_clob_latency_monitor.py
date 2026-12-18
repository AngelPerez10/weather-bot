"""Latency instrumentation for the CLOB REST client.

Polymarket rate-limits by throttling rather than rejecting: past the limit
Cloudflare queues the request and adds latency instead of returning 429, and the
eventual 429 carries no Retry-After or X-RateLimit headers. Error counters
therefore cannot see a rate problem at all -- only the latency distribution can,
which is what these tests pin down.
"""

from __future__ import annotations

import httpx
import pytest

from weather_trader.market_data import ClobMarketDataClient


def _client_with(handler: object) -> ClobMarketDataClient:
    client = ClobMarketDataClient("https://clob.example", 5.0)
    client._client = httpx.AsyncClient(
        base_url="https://clob.example",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )
    return client


def test_latency_stats_start_empty() -> None:
    client = ClobMarketDataClient("https://clob.example", 5.0)
    stats = client.latency_stats
    assert stats["requests"] == 0
    assert stats["samples"] == 0
    assert stats["p50_ms"] is None
    assert stats["p95_ms"] is None
    assert stats["max_ms"] is None


async def test_successful_requests_are_timed_even_without_errors() -> None:
    """The throttling signature is latency moving while nothing errors."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = _client_with(handler)
    await client.books([f"token-{index}" for index in range(250)])

    stats = client.latency_stats
    # 250 tokens chunk into 3 batches of <=100.
    assert stats["requests"] == 3
    assert stats["samples"] == 3
    assert stats["throttled"] == 0
    assert stats["p50_ms"] is not None and stats["p50_ms"] >= 0
    assert stats["p95_ms"] is not None
    assert stats["max_ms"] >= stats["p50_ms"]

    await client.aclose()


async def test_a_429_is_counted_as_throttled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    client = _client_with(handler)
    with pytest.raises(httpx.HTTPStatusError) as rejected:
        await client.books(["token-a"])
    assert rejected.value.response.status_code == 429

    assert client.latency_stats["throttled"] == 1
    assert client.latency_stats["requests"] == 1

    await client.aclose()


async def test_a_timeout_still_records_its_latency() -> None:
    """A timeout is itself a latency signal and must not vanish from the window."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    client = _client_with(handler)
    with pytest.raises(httpx.ConnectTimeout):
        await client.books(["token-a"])

    stats = client.latency_stats
    assert stats["requests"] == 1
    assert stats["samples"] == 1
    assert stats["max_ms"] is not None

    await client.aclose()


def test_percentiles_use_the_recent_window_and_track_the_distribution() -> None:
    client = ClobMarketDataClient("https://clob.example", 5.0)
    for value in range(1, 101):
        client._record_latency(float(value))

    stats = client.latency_stats
    assert stats["requests"] == 100
    assert stats["samples"] == 100
    assert stats["p50_ms"] == pytest.approx(50.0, abs=1.0)
    assert stats["p95_ms"] == pytest.approx(95.0, abs=1.0)
    assert stats["max_ms"] == 100.0


def test_the_sample_window_stays_bounded() -> None:
    client = ClobMarketDataClient("https://clob.example", 5.0)
    for value in range(2000):
        client._record_latency(float(value))

    stats = client.latency_stats
    # Every request is still counted, but only the recent window is retained so
    # the percentiles describe current health rather than the whole run.
    assert stats["requests"] == 2000
    assert stats["samples"] == 500
    assert stats["max_ms"] == 1999.0
