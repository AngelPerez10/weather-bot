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
        assert request.url.params["vars"] == "air_temp,sea_level_pressure"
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


def _network_payload(
    stid: str,
    shortname: str,
    rows: list[tuple[str, float, float | None]],
) -> dict:
    return {
        "SUMMARY": {"RESPONSE_CODE": 1, "RESPONSE_MESSAGE": "OK"},
        "STATION": [
            {
                "STID": stid,
                "SHORTNAME": shortname,
                "OBSERVATIONS": {
                    "date_time": [ts for ts, _, _ in rows],
                    "air_temp_set_1": [t for _, t, _ in rows],
                    "sea_level_pressure_set_1": [p for _, _, p in rows],
                },
            }
        ],
    }


async def test_hourly_only_keeps_scheduled_asos_reports_and_drops_five_minute_rows() -> (
    None
):
    """The Austin 2026-08-31 case, reproduced.

    The five-minute ASOS stream read 38.0C (100F) while the scheduled 20:53Z
    METAR -- the only row carrying sea level pressure, and the only one the
    resolution page's hourly view shows -- read 37.2C (99F). A market that
    settles on that view must never see the 38.0C rows.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_network_payload(
                "KAUS",
                "ASOS/AWOS",
                [
                    ("2026-08-31T20:45:00Z", 38.0, None),   # 5-minute
                    ("2026-08-31T20:53:00Z", 37.2, 1012.3),  # scheduled METAR
                    ("2026-08-31T21:00:00Z", 38.0, None),   # 5-minute
                    ("2026-08-31T21:15:00Z", 38.0, None),   # 5-minute
                ],
            ),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        every_row = await provider.daily_extrema(
            station_id="KAUS",
            timezone="America/Chicago",
            local_date=date(2026, 8, 31),
        )
        hourly = await provider.daily_extrema(
            station_id="KAUS",
            timezone="America/Chicago",
            local_date=date(2026, 8, 31),
            hourly_only=True,
        )

    assert every_row.maximum_celsius == Decimal("38.0")
    assert hourly.maximum_celsius == Decimal("37.2")
    assert hourly.observation_count == 1


async def test_hourly_only_uses_top_of_hour_rows_for_non_asos_networks() -> None:
    # GLOBAL-METAR sites report no sea level pressure, so the resolution page
    # falls back to the minutes bracketing the top of the hour.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_network_payload(
                "NZWN",
                "GLOBAL-METAR",
                [
                    ("2026-08-31T18:00:00Z", 5.0, None),   # :00 -> kept
                    ("2026-08-31T18:30:00Z", 2.0, None),   # :30 -> dropped
                    ("2026-08-31T19:00:00Z", 6.0, None),   # :00 -> kept
                ],
            ),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        hourly = await provider.daily_extrema(
            station_id="NZWN",
            timezone="Pacific/Auckland",
            local_date=date(2026, 9, 1),
            hourly_only=True,
        )

    assert hourly.minimum_celsius == Decimal("5.0")
    assert hourly.observation_count == 2


async def test_hourly_only_fails_closed_when_no_scheduled_report_exists_yet() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_network_payload(
                "KAUS",
                "ASOS/AWOS",
                [("2026-08-31T20:45:00Z", 38.0, None)],
            ),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(token="public-token", client=client)
        with pytest.raises(WeatherProviderError):
            await provider.daily_extrema(
                station_id="KAUS",
                timezone="America/Chicago",
                local_date=date(2026, 8, 31),
                hourly_only=True,
            )


def test_requires_exactly_one_of_token_or_api_key() -> None:
    with pytest.raises(ValueError):
        WeatherGovTimeseriesProvider()
    with pytest.raises(ValueError):
        WeatherGovTimeseriesProvider(token="a", api_key="b")


async def test_api_key_mode_exchanges_for_a_token_before_the_first_request() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/auth"):
            assert request.url.params["apikey"] == "real-account-key"
            return httpx.Response(200, json={"TOKEN": "exchanged-token"})
        assert request.url.params["token"] == "exchanged-token"
        return httpx.Response(200, json=_timeseries_payload("RJTT", [("2026-08-31T04:00:00Z", 24.5)]))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(api_key="real-account-key", client=client)
        extrema = await provider.daily_extrema(
            station_id="rjtt", timezone="Asia/Tokyo", local_date=date(2026, 8, 31)
        )

    assert calls == ["/auth", "/stations/timeseries"]
    assert extrema.maximum_celsius == Decimal("24.5")


async def test_api_key_mode_re_exchanges_once_after_a_401() -> None:
    tokens_issued = ["stale-token", "fresh-token"]
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/auth"):
            return httpx.Response(200, json={"TOKEN": tokens_issued.pop(0)})
        if request.url.params["token"] == "stale-token":
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json=_timeseries_payload("RJTT", [("2026-08-31T04:00:00Z", 24.5)]))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = WeatherGovTimeseriesProvider(api_key="real-account-key", client=client)
        extrema = await provider.daily_extrema(
            station_id="rjtt", timezone="Asia/Tokyo", local_date=date(2026, 8, 31)
        )

    assert calls == ["/auth", "/stations/timeseries", "/auth", "/stations/timeseries"]
    assert extrema.maximum_celsius == Decimal("24.5")
