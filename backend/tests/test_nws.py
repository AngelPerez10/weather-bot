from decimal import Decimal

import httpx

from weather_trader.weather import NationalWeatherServiceProvider


async def test_nws_provider_normalizes_celsius_observation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/stations/KJFK/observations/latest"
        return httpx.Response(
            200,
            json={
                "properties": {
                    "timestamp": "2026-08-07T17:00:00+00:00",
                    "temperature": {"value": 31.5},
                    "reportType": "METAR",
                    "rawMessage": "METAR KJFK",
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        observation = await NationalWeatherServiceProvider(client).latest_observation(
            "kjfk"
        )
    assert observation.temperature_celsius == Decimal("31.5")
    assert observation.source == "noaa_nws"
