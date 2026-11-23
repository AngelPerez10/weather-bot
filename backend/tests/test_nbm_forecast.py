"""NOAA NBM hourly guidance as the forecast lane's fallback (2026-11-23)."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from weather_trader.weather import EnsembleForecastError
from weather_trader.weather.nbm import (
    NBM_SOURCE,
    NbmHourlyProvider,
    parse_nbh_block,
)

# Real NBH block for KLGA, 2026-11-23 21Z cycle (public-domain NOAA data).
KLGA_BLOCK = [
    " KLGA   NBM  NBH GUIDANCE    11/23/2026  2100 UTC",
    " UTC  22 23 00 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15 16 17 18 19 20 21 22 ",
    " TMP  61 59 58 57 55 54 52 51 50 50 48 47 46 45 44 45 46 47 48 49 49 49 49 49 47",
    " TSD   2  2  2  2  3  3  2  2  2  2  2  2  2  3  3  2  2  2  2  2  2  1  1  1  1",
]
NOW = datetime(2026, 11, 23, 22, 40, tzinfo=UTC)  # 17:40 in New York


def test_parses_the_real_bulletin_with_the_day_rollover() -> None:
    guidance = parse_nbh_block(KLGA_BLOCK)

    assert guidance is not None
    assert guidance.station_id == "KLGA"
    assert guidance.cycle == datetime(2026, 11, 23, 21, tzinfo=UTC)
    assert guidance.valid_times[0] == datetime(2026, 11, 23, 22, tzinfo=UTC)
    assert guidance.valid_times[2] == datetime(2026, 11, 24, 0, tzinfo=UTC)
    assert guidance.valid_times[-1] == datetime(2026, 11, 24, 22, tzinfo=UTC)
    assert guidance.temperature_f[:3] == (Decimal(61), Decimal(59), Decimal(58))
    assert guidance.sigma_f[4] == Decimal(3)


def test_three_digit_values_are_read_by_column_not_by_whitespace() -> None:
    block = [
        " KPHX   NBM  NBH GUIDANCE    07/15/2026  1800 UTC",
        " UTC  19 20 21 ",
        " TMP  99100101",
        " TSD   2  2  2",
    ]
    guidance = parse_nbh_block(block)

    assert guidance is not None
    assert guidance.temperature_f == (Decimal(99), Decimal(100), Decimal(101))


def test_a_block_without_tsd_fails_closed() -> None:
    assert parse_nbh_block(KLGA_BLOCK[:3]) is None


def _forecast(provider: NbmHourlyProvider, **overrides):
    arguments = {
        "station_id": "KLGA",
        "timezone": "America/New_York",
        "target_date": date(2026, 11, 23),
        "now": NOW,
        "observed_maximum_celsius": Decimal("16.1"),  # 61F already seen today
        "observed_minimum_celsius": Decimal("7.0"),
        "latest_temperature_celsius": Decimal("16.1"),
        "guidance": parse_nbh_block(KLGA_BLOCK),
    }
    arguments.update(overrides)
    return provider.forecast(**arguments)


def test_projects_the_rest_of_the_running_day_with_observed_extremes() -> None:
    forecast = _forecast(NbmHourlyProvider())

    assert forecast.source == NBM_SOURCE
    assert forecast.member_count == 101
    assert forecast.model_count == 3
    # Remaining local hours of the 23rd: 17:00-23:00 New York = 22Z-04Z.
    # The observed 16.1C maximum dominates every member's maximum.
    assert min(forecast.member_maxima_celsius) == Decimal("16.1")
    # Minimum members spread around the evening low (52F = 11.1C at 04Z),
    # never above what was already observed (7.0C).
    assert max(forecast.member_minima_celsius) == Decimal("7.0")


def test_minimum_members_spread_with_the_hourly_sigma() -> None:
    forecast = _forecast(
        NbmHourlyProvider(),
        observed_minimum_celsius=Decimal(20),  # nothing colder seen yet
    )
    minima = sorted(forecast.member_minima_celsius)
    median = minima[50]
    # 04Z: 52F (11.11C); bias = 16.1 - 16.11 ~ 0.
    assert abs(median - Decimal("11.1")) < Decimal("0.1")
    # 1.5F floor on a 2F TSD -> sigma 2F = 1.11C; the extreme members sit
    # ~2.6 sigma out.
    assert minima[0] < median - Decimal("2.5")
    # The coldest hour moves with z, so the spread stays roughly symmetric
    # (a warmer member's minimum may shift to a different hour).
    assert minima[-1] - median > Decimal(2)


def test_bias_is_capped_like_the_open_meteo_projection() -> None:
    forecast = _forecast(
        NbmHourlyProvider(max_bias_celsius=Decimal("2.5")),
        latest_temperature_celsius=Decimal(25),
    )
    assert forecast.bias_capped
    assert forecast.bias_celsius == Decimal("2.5")


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"now": NOW + timedelta(hours=4)}, "nbm_cycle_stale"),
        ({"target_date": date(2026, 11, 24)}, "nbm_running_day_only"),
        ({"now": datetime(2026, 11, 23, 21, 30, tzinfo=UTC)}, "nbm_current_hour_missing"),
    ],
)
def test_unusable_guidance_fails_closed(overrides, error) -> None:
    with pytest.raises(EnsembleForecastError, match=error):
        _forecast(NbmHourlyProvider(), **overrides)


def test_runtime_uses_nbm_only_where_open_meteo_has_no_forecast() -> None:
    from types import SimpleNamespace

    from weather_trader.config import Settings
    from weather_trader.runtime import DiscoveryRuntime

    provider = NbmHourlyProvider()
    provider.blocks = {
        "KLGA": KLGA_BLOCK,
        "KJFK": [KLGA_BLOCK[0].replace("KLGA", "KJFK"), *KLGA_BLOCK[1:]],
    }

    async def no_download(now: datetime) -> bool:
        return False

    provider.refresh = no_download  # type: ignore[method-assign]
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper", nbm_enabled=True)
    runtime._nbm = provider
    runtime._nbm_checked_at = None
    runtime._nbm_forecast_cache = {}
    runtime._paper_nbm_refresh_error = None
    runtime._paper_nbm_last_rebuild_at = None
    runtime._paper_entry_inputs_revision = 0
    runtime._paper_pending_entry_station_ids = set()
    runtime._read_model = SimpleNamespace(specs={})
    today = date(2026, 11, 23)
    from weather_trader.weather import EnsembleExtremeForecast

    def open_meteo_at(generated_at: datetime) -> EnsembleExtremeForecast:
        return EnsembleExtremeForecast(
            station_id="KLGA",
            local_date=today,
            generated_at=generated_at,
            member_maxima_celsius=(Decimal(16),) * 100,
            member_minima_celsius=(Decimal(7),) * 100,
            model_count=4,
            bias_celsius=Decimal(0),
        )

    open_meteo = open_meteo_at(datetime.now(UTC))
    runtime._forecast_cache = {("KLGA", today): open_meteo}
    runtime._active_forecast_stations = lambda now: {
        ("KLGA", today): "America/New_York",
        ("KJFK", today): "America/New_York",
        ("KJFK", today + timedelta(days=1)): "America/New_York",
    }
    runtime._extrema = lambda station, timezone, day: SimpleNamespace(
        maximum_celsius=Decimal("16.1"),
        minimum_celsius=Decimal("7.0"),
        latest_temperature_celsius=Decimal("16.1"),
    )

    asyncio.run(runtime._refresh_nbm(NOW))

    assert runtime._candidate_forecast(("KLGA", today)) is open_meteo
    fallback = runtime._candidate_forecast(("KJFK", today))
    assert fallback is not None and fallback.source == NBM_SOURCE
    assert runtime._candidate_forecast(("KJFK", today + timedelta(days=1))) is None
    # Only the station that actually runs on the fallback wakes the engine.
    assert runtime._paper_pending_entry_station_ids == {"KJFK"}
    assert runtime._paper_entry_inputs_revision == 1

    # 2026-11-23 review: an Open-Meteo forecast left over from before the
    # quota ran out must not hide the fresh NBM fallback.
    runtime._forecast_cache = {("KLGA", today): open_meteo_at(datetime.now(UTC) - timedelta(hours=3))}
    runtime._nbm_forecast_cache[("KLGA", today)] = fallback
    assert runtime._candidate_forecast(("KLGA", today)) is fallback


def test_refresh_downloads_only_a_newer_cycle_and_keeps_every_station() -> None:
    body = "\n".join(
        [
            *KLGA_BLOCK,
            " DPT  44 42 39",
            " TMPT2  NBM  NBH GUIDANCE    11/23/2026  2100 UTC",
            " UTC  22 23 ",
            " TMP  40 41",
            " TSD   2  2",
        ]
    )
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if "/blend.20261123/21/" in request.url.path:
            return httpx.Response(200, text=body if request.method == "GET" else "")
        return httpx.Response(404)

    async def run() -> tuple[bool, bool]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = NbmHourlyProvider(base_url="https://nbm.test/prod", client=client)
            first = await provider.refresh(NOW)
            second = await provider.refresh(NOW)
            assert provider.cycle == datetime(2026, 11, 23, 21, tzinfo=UTC)
            # A station whose name starts with an element code is its own block.
            assert set(provider.blocks) == {"KLGA", "TMPT2"}
            assert provider.guidance("klga") is not None
            return first, second

    first, second = asyncio.run(run())

    assert (first, second) == (True, False)
    # One download of the 21Z cycle, plus one cold-start try at 20Z (404 here).
    gets = [path for method, path in requests if method == "GET"]
    assert sum(1 for path in gets if "/21/" in path) == 1
    assert sum(1 for path in gets if "/20/" in path) == 1


def test_the_current_hour_comes_from_the_previous_cycle() -> None:
    """Live 2026-11-23 22:50Z: the 22Z cycle starts at 23Z, so on its own
    every station failed with nbm_current_hour_missing."""

    newest = [
        " KLGA   NBM  NBH GUIDANCE    11/23/2026  2200 UTC",
        " UTC  23 00 01 ",
        " TMP  59 58 57",
        " TSD   2  2  2",
    ]
    provider = NbmHourlyProvider()
    provider.blocks = {"KLGA": newest}
    provider.previous_blocks = {"KLGA": KLGA_BLOCK}  # 21Z: 22Z..22Z next day

    guidance = provider.guidance("KLGA")

    assert guidance is not None
    assert guidance.cycle == datetime(2026, 11, 23, 22, tzinfo=UTC)
    assert guidance.valid_times[:2] == (
        datetime(2026, 11, 23, 22, tzinfo=UTC),
        datetime(2026, 11, 23, 23, tzinfo=UTC),
    )
    # Only the uncovered 22Z hour is borrowed; 23Z onward is the newest run.
    assert guidance.temperature_f == (Decimal(61), Decimal(59), Decimal(58), Decimal(57))
    forecast = _forecast(provider, guidance=None, now=NOW)
    assert forecast.member_count == 101


def test_real_header_variants_parse() -> None:
    """2026-11-23 review: archived bulletins carry a version token and an
    unpadded month; six-digit buoy ids also exist."""

    for header, station in (
        (" 086092 NBM V5.0 NBH GUIDANCE    9/05/2026  2100 UTC", "086092"),
        (" KLGA    NBM V4.2 NBH GUIDANCE    1/05/2027  2100 UTC", "KLGA"),
    ):
        guidance = parse_nbh_block([header, *KLGA_BLOCK[1:]])
        assert guidance is not None and guidance.station_id == station


def test_an_unreadable_header_does_not_leak_rows_into_the_previous_block() -> None:
    body = "\n".join(
        [
            *KLGA_BLOCK,
            " XX NBM ??? NBH GUIDANCE garbled",
            " UTC  22 23 ",
            " TMP  80 80",
            " TSD   9  9",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "/21/" in request.url.path:
            return httpx.Response(200, text=body if request.method == "GET" else "")
        return httpx.Response(404)

    async def run() -> NbmHourlyProvider:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = NbmHourlyProvider(base_url="https://nbm.test/prod", client=client)
            await provider.refresh(NOW)
            return provider

    provider = asyncio.run(run())
    guidance = provider.guidance("KLGA")
    assert guidance is not None
    assert guidance.temperature_f[0] == Decimal(61)  # not the garbled block's 80


def test_a_cooling_evening_does_not_invent_new_highs() -> None:
    """The current hour is already measured: spreading it by TSD put 30 of
    101 members above the observed maximum while every later hour cools."""

    forecast = _forecast(NbmHourlyProvider())

    # Next hour forecasts 59F (15.0C), 1.1C below the reading: even the top
    # member (z~2.6 on a lead-scaled sigma) barely passes the observed max.
    above = [value for value in forecast.member_maxima_celsius if value > Decimal("16.1")]
    assert max(forecast.member_maxima_celsius) < Decimal("16.7")  # never 62F
    assert len(above) <= 3
