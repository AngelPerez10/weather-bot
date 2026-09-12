from datetime import date
from decimal import Decimal

import httpx
import pytest

from weather_trader.weather import NationalWeatherServiceProvider
from weather_trader.weather.aviation_weather import WeatherProviderError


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


def _feature(timestamp: str, value: float | None, *, raw: str | None) -> dict:
    return {
        "properties": {
            "timestamp": timestamp,
            "temperature": {"unitCode": "wmoUnit:degC", "value": value},
            "reportType": "METAR" if raw else None,
            "rawMessage": raw,
        }
    }


async def test_observations_for_day_skips_rows_that_failed_quality_control() -> None:
    """One QC-rejected row must not discard the rest of the day.

    KMIA published a +TSRA special on 2026-09-01T22:44Z whose temperature came
    back null. Raising on it threw away the other 280 readings, so the station
    held no contractual extrema for the rest of the day and every Miami market
    was refused for missing confirmation.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/stations/KMIA/observations"
        return httpx.Response(
            200,
            json={
                "features": [
                    _feature("2026-09-01T21:53:00+00:00", 31.7, raw="METAR KMIA 1"),
                    _feature("2026-09-01T22:44:00+00:00", None, raw="SPECI KMIA"),
                    _feature("2026-09-01T22:53:00+00:00", 30.0, raw="METAR KMIA 2"),
                ]
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        observations = await NationalWeatherServiceProvider(
            client
        ).observations_for_day("KMIA", date(2026, 9, 1))

    assert [item.temperature_celsius for item in observations] == [
        Decimal("31.7"),
        Decimal("30.0"),
    ]
    # The surviving rows must stay eligible for an hourly-only market.
    assert all(item.hourly_report for item in observations)


async def test_get_retries_transient_server_error_then_succeeds() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"features": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        observations = await NationalWeatherServiceProvider(
            client
        ).observations_for_day("KMIA", date(2026, 9, 1))

    assert observations == []
    assert attempts == 3


async def test_observations_for_day_pads_the_query_window_across_utc_midnight() -> None:
    """KATL (UTC-4/-5) 2026-09-11 shape: right after UTC midnight, the station's

    own local day had already started hours earlier, but a bare
    `local_date 00:00-23:59Z` window queried the wrong UTC day and came back
    empty -- every hourly-only KATL/KAUS/KDAL/KHOU/KLGA/KMIA/KORD market went
    blind for hours. The fetch must widen a day on each side so the true
    local day's rows are always inside what gets requested.
    """

    seen_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(request.url.params)
        return httpx.Response(200, json={"features": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        await NationalWeatherServiceProvider(client).observations_for_day(
            "KATL", date(2026, 9, 11)
        )

    assert seen_params["start"] == "2026-09-10T00:00:00+00:00"
    assert seen_params["end"] == "2026-09-12T23:59:59+00:00"


async def test_get_does_not_retry_a_client_error() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = NationalWeatherServiceProvider(client)
        with pytest.raises(WeatherProviderError):
            await provider.observations_for_day("KMIA", date(2026, 9, 1))

    assert attempts == 1


async def test_observations_for_day_recovers_scheduled_reports_missing_their_metar_text() -> None:
    """KDAL 2026-09-12: api.weather.gov served the 05:53Z hourly report with
    its tenths temperature (27.2C, the coded T02720211) but no rawMessage, so
    the hourly-only primary maximum started the day at 26.1C while every METAR
    feed read 27.2C -- a spurious disagreement. The station's own :53 schedule,
    visible in the rows that do carry text, recovers it. Five-minute sensor
    rows (on :00/:05/...) are never promoted."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "features": [
                    _feature("2026-09-12T04:53:00+00:00", 27.8, raw="KDAL 120453Z"),
                    _feature("2026-09-12T05:50:00+00:00", 27.0, raw=None),
                    _feature("2026-09-12T05:53:00+00:00", 27.2, raw=None),
                    _feature("2026-09-12T05:55:00+00:00", 27.0, raw=None),
                    _feature("2026-09-12T06:53:00+00:00", 26.1, raw="KDAL 120653Z"),
                ]
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        observations = await NationalWeatherServiceProvider(
            client
        ).observations_for_day("KDAL", date(2026, 9, 12))

    flags = {item.observed_at.strftime("%H:%M"): item.hourly_report for item in observations}
    assert flags == {
        "04:53": True,
        "05:50": False,
        "05:53": True,
        "05:55": False,
        "06:53": True,
    }


async def test_scheduled_report_recovery_never_uses_a_five_minute_boundary() -> None:
    """A station filing on :55 shares that minute with the sensor stream, so
    text-less rows there stay interim -- promoting them would re-open the
    Austin 2026-08-31 misreading the hourly filter exists to prevent."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "features": [
                    _feature("2026-09-12T04:55:00+00:00", 27.8, raw="KXXX 120455Z"),
                    _feature("2026-09-12T05:55:00+00:00", 30.0, raw=None),
                ]
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        observations = await NationalWeatherServiceProvider(
            client
        ).observations_for_day("KXXX", date(2026, 9, 12))

    assert [item.hourly_report for item in observations] == [True, False]
