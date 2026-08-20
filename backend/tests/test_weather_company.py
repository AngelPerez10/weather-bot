from datetime import UTC, datetime
from decimal import Decimal

import httpx

from weather_trader.weather import WeatherCompanyObservationProvider


async def test_twc_fetches_icao_currents_without_exposing_key_in_model() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        station_id = request.url.params["icaoCode"]
        assert request.url.params["apiKey"] == "secret"
        assert request.url.params["units"] == "m"
        return httpx.Response(
            200,
            json={
                "temperature": 26,
                "validTimeUtc": 1_787_241_693,
                "expirationTimeUtc": 1_787_242_293,
                "station": station_id,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherCompanyObservationProvider(
            "secret", client=client, max_concurrency=2
        )
        observations = await provider.latest_observations_for_stations(
            ["KDEN", "KJFK", "KDEN"]
        )

    assert len(requests) == 2
    assert len(observations) == 2
    assert observations[0].temperature_celsius == Decimal(26)
    assert observations[0].observed_at == datetime.fromtimestamp(
        1_787_241_693, UTC
    )
    assert observations[0].source == "twc_currents_on_demand"
    assert observations[0].quality_flags == ("blended_current", "comparison_only")
    assert "secret" not in (observations[0].raw_report or "")
    assert provider.request_count == 2
    assert provider.success_count == 2
    assert provider.failure_count == 0


async def test_twc_keeps_partial_results_when_one_station_fails() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["icaoCode"] == "KDEN":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={"temperature": 20.5, "validTimeUtc": "2026-08-20T18:00:00Z"},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherCompanyObservationProvider("secret", client=client)
        observations = await provider.latest_observations_for_stations(["KDEN", "KJFK"])

    assert [item.station_id for item in observations] == ["KJFK"]
    assert provider.success_count == 1
    assert provider.failure_count == 1
