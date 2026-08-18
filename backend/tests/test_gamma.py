from __future__ import annotations

import httpx

from weather_trader.discovery.gamma import GammaClient


async def test_gamma_uses_keyset_cursor_pagination() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={"events": [{"id": "event-1"}], "next_cursor": "cursor-1"},
            )
        return httpx.Response(
            200,
            json={"events": [{"id": "event-2"}], "next_cursor": None},
        )

    client = GammaClient(
        "https://gamma.test",
        10,
        transport=httpx.MockTransport(handler),
    )
    try:
        events = [event async for event in client.iter_active_events(page_size=25)]
    finally:
        await client.aclose()

    assert [event["id"] for event in events] == ["event-1", "event-2"]
    assert requests[0].url.path == "/events/keyset"
    assert requests[0].url.params["limit"] == "25"
    assert requests[0].url.params["tag_slug"] == "weather"
    assert "after_cursor" not in requests[0].url.params
    assert requests[1].url.params["after_cursor"] == "cursor-1"
