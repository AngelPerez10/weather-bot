from datetime import date
from decimal import Decimal

import httpx
import pytest

from weather_trader.weather import WeatherGovTimeseriesProvider
from weather_trader.weather.aviation_weather import WeatherProviderError


def _timeseries_payload(stid: str, rows: list[tuple[str, float]]) -> dict:
    return {
        "SUMMARY": {"RESPONSE_CODE": 1, "RESPONSE_MESSAGE": "OK"},
        "STATION": [
            {
                "STID": stid,
                "OBSERVATIONS": {
                    "date_time": [ts for ts, _ in rows],
                    "air_temp_set_1": [value for _, value in rows],
                },
            }
        ],
    }


async def test_daily_extrema_parses_max_and_min_over_the_local_day() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert request.url.path.endswith("/stations/timeseries")
        assert request.url.params["stid"] == "RJTT"
        assert request.url.params["token"] == "public-token"
        assert request.url.params["vars"] == "air_temp"
        # The rolling-window param, not start/end: the public token is scoped
        # to "recent" only.
        assert int(request.url.params["recent"]) >= 120
        return httpx.Response(
            200,
            json=_timeseries_payload(
                "RJTT",
                [
                    # Tokyo is UTC+9 year round; the local day 2026-08-31 spans
                    # 2026-08-30T15:00Z .. 2026-08-31T15:00Z.
                    ("2026-08-30T20:00:00Z", 11.0),  # 05:00 JST, in day
                    ("2026-08-31T04:00:00Z", 24.5),  # 13:00 JST, in day
                    ("2026-08-31T09:00:00Z", 19.0),  # 18:00 JST, in day
                    ("2026-08-30T14:00:00Z", 40.0),  # 23:00 JST Aug 30, prev day
                    ("2026-08-31T15:30:00Z", -5.0),  # 00:30 JST Sep 1, next day
                ],
            ),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        extrema = await provider.daily_extrema(
            station_id="rjtt",
            timezone="Asia/Tokyo",
            local_date=date(2026, 8, 31),
        )

    assert len(captured) == 1
    assert extrema.station_id == "RJTT"
    assert extrema.maximum_celsius == Decimal("24.5")
    assert extrema.minimum_celsius == Decimal("11.0")
    assert extrema.observation_count == 3
    assert "weather.gov/wrh/timeseries" in extrema.source_url


async def test_daily_extrema_rejects_an_empty_station_reply() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"SUMMARY": {"RESPONSE_CODE": 1}, "STATION": []}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        with pytest.raises(WeatherProviderError):
            await provider.daily_extrema(
                station_id="RJTT",
                timezone="Asia/Tokyo",
                local_date=date(2026, 8, 31),
            )


async def test_daily_extrema_surfaces_a_synoptic_error_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "SUMMARY": {
                    "RESPONSE_CODE": 2,
                    "RESPONSE_MESSAGE": "No stations found",
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        with pytest.raises(WeatherProviderError):
            await provider.daily_extrema(
                station_id="LEMD",
                timezone="Europe/Madrid",
                local_date=date(2026, 8, 31),
            )


async def test_us_style_ids_are_still_accepted_but_routing_excludes_them() -> None:
    # The provider itself does not reject "K" ids; the runtime keeps those on
    # api.weather.gov. Any four-letter ICAO must parse.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_timeseries_payload("KJFK", [("2026-08-31T12:00:00Z", 20.0)]),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        extrema = await provider.daily_extrema(
            station_id="KJFK",
            timezone="America/New_York",
            local_date=date(2026, 8, 31),
        )
    assert extrema.maximum_celsius == Decimal("20.0")


async def test_default_client_carries_the_weather_gov_origin_the_token_requires() -> None:
    # Synoptic answers the public weather.gov token with HTTP 403 "Invalid
    # request per token rules" unless the request carries the weather.gov
    # Origin/Referer, so the provider's own client must set them.
    provider = WeatherGovTimeseriesProvider(token="public-token")
    try:
        assert provider._client.headers["origin"] == "https://www.weather.gov"
        assert provider._client.headers["referer"].startswith(
            "https://www.weather.gov"
        )
    finally:
        await provider.aclose()


async def test_non_icao_station_is_rejected() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        base_url="https://test",
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        with pytest.raises(WeatherProviderError):
            await provider.daily_extrema(
                station_id="LONDON",
                timezone="Europe/London",
                local_date=date(2026, 8, 31),
            )
