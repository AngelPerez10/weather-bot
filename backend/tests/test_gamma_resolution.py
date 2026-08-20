import json

import httpx

from weather_trader.discovery.gamma import GammaClient


async def test_gamma_market_resolution_requires_closed_unambiguous_prices() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/markets/42"
        return httpx.Response(
            200,
            json={
                "id": "42",
                "closed": True,
                "outcomes": json.dumps(["Yes", "No"]),
                "outcomePrices": json.dumps(["0", "1"]),
            },
        )

    client = GammaClient(
        "https://gamma.test",
        2,
        transport=httpx.MockTransport(handler),
    )
    try:
        resolution = await client.get_market_resolution("42")
    finally:
        await client.aclose()

    assert resolution.closed
    assert resolution.resolved
    assert resolution.outcome_prices["no"] == 1


async def test_gamma_market_resolution_rejects_provisional_prices() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "42",
                "closed": True,
                "outcomes": ["Yes", "No"],
                "outcomePrices": ["0.04", "0.96"],
            },
        )

    client = GammaClient(
        "https://gamma.test",
        2,
        transport=httpx.MockTransport(handler),
    )
    try:
        resolution = await client.get_market_resolution("42")
    finally:
        await client.aclose()

    assert resolution.closed
    assert not resolution.resolved
