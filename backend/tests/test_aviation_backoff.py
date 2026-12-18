"""Rate limits must release the loader while preserving the server's deadline."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from weather_trader.weather.aviation_quota import AviationQuota
from weather_trader.weather.aviation_weather import AviationWeatherProvider, WeatherProviderError
from weather_trader.weather.validation import ResolutionSourceVerifier


async def test_one_hour_rejection_returns_an_error_without_sleep_or_recursive_retries(monkeypatch):
    clock = 100.0
    monkeypatch.setattr("weather_trader.weather.aviation_quota.monotonic", lambda: clock)
    calls: list[str] = []

    def reply(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(204)

    async with httpx.AsyncClient(
        base_url="https://aviationweather.gov", transport=httpx.MockTransport(reply)
    ) as http:
        provider = AviationWeatherProvider(http)
        async with asyncio.timeout(0.35):
            with pytest.raises(WeatherProviderError, match="3600"):
                await provider.observations_for_stations(["KDEN", "KORD"], hours=2)
            with pytest.raises(WeatherProviderError, match="3600"):
                await provider.station_metadata_for_stations(["KDEN", "KORD"])
            assert provider.quota.blocked_seconds == 3600
            assert provider.quota.rate_limits == 1
            clock += 3599
            with pytest.raises(WeatherProviderError):
                await provider.observations_for_day("KDEN", datetime.now(UTC).date())
            assert calls == ["/api/data/metar"]
            clock += 1
            assert await provider.observations_for_stations(["KDEN"], hours=2) == []
            assert provider.quota.blocked_seconds == 0
            assert calls == ["/api/data/metar", "/api/data/metar"]


async def test_http_date_from_a_probe_blocks_only_awc_and_never_holds_the_weather_queue():
    async def reply(request):
        if request.url.host == "aviationweather.gov":
            date = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)
            return httpx.Response(429, headers={"Retry-After": date})
        return httpx.Response(204)

    async with httpx.AsyncClient(
        base_url="https://aviationweather.gov", transport=httpx.MockTransport(reply)
    ) as http:
        provider = AviationWeatherProvider(http)
        verifier = ResolutionSourceVerifier(
            frozenset({"aviationweather.gov", "www.weather.gov"}),
            http,
            aviation_quota=provider.quota,
        )
        await verifier.verify("https://aviationweather.gov/api/data/metar")
        async with asyncio.timeout(0.35):
            with pytest.raises(WeatherProviderError):
                await provider.latest_observation("KJFK")
            assert (await verifier.verify("https://www.weather.gov/other")).accessible
        assert 3598 <= provider.quota.blocked_seconds <= 3600


async def test_local_budget_exhaustion_is_distinct_from_a_remote_rejection():
    quota = AviationQuota(per_minute=2, weather_reserve=1, spacing=0)
    assert await quota.reserve()
    assert await quota.reserve()
    async with asyncio.timeout(0.25):
        assert not await quota.reserve()
    assert quota.deferred_weather == 1
    assert quota.blocked_seconds == quota.rate_limits == 0
    assert 58 <= quota.weather_retry_seconds <= 60


async def test_rejection_cancels_companion_chunks_and_releases_a_shared_loader():
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def reply(request):
        calls.append(request.url.params["ids"])
        if len(calls) == 1:
            await started.wait()
            return httpx.Response(429, headers={"Retry-After": "3600"})
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with httpx.AsyncClient(
        base_url="https://aviationweather.gov", transport=httpx.MockTransport(reply)
    ) as http:
        provider = AviationWeatherProvider(http)
        provider._station_chunk_size = 1
        shared = asyncio.Lock()
        async with asyncio.timeout(0.8):
            async with shared:
                with pytest.raises(WeatherProviderError, match="3600"):
                    await provider.observations_for_stations(["KLGA", "KJFK", "KORD"], hours=2)
            async with shared:
                assert cancelled.is_set()
                assert len(calls) == 2


async def test_http_date_header_is_honored_by_the_metar_data_endpoint():
    def reply(_request):
        date = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)
        return httpx.Response(429, headers={"Retry-After": date})

    async with httpx.AsyncClient(
        base_url="https://aviationweather.gov", transport=httpx.MockTransport(reply)
    ) as http:
        provider = AviationWeatherProvider(http)
        with pytest.raises(WeatherProviderError, match="http_429"):
            await provider.latest_observation("KJFK")
        assert 3598 <= provider.quota.blocked_seconds <= 3600


@pytest.mark.parametrize("value", ["", "not-a-time", "-100", "0", "999999999999999999"])
async def test_invalid_and_extreme_waits_have_a_safe_bound(value):
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(429, headers={"Retry-After": value})
    )
    async with httpx.AsyncClient(
        base_url="https://aviationweather.gov", transport=transport
    ) as http:
        provider = AviationWeatherProvider(http)
        with pytest.raises(WeatherProviderError):
            await provider.station_metadata_for_stations(["KDEN"])
        assert provider.quota.blocked_seconds in {60, 86_400}
        assert not await provider.quota.reserve()
        assert provider.quota.deferred_weather == 1
