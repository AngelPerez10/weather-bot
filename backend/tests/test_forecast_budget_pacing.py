"""The free Open-Meteo plan has a daily weighted-call budget (2026-11-23).

A full refresh re-downloaded every station whenever one new market day became
requestable, and the 30-minute schedule ignored how much budget was left, so
the forecast lane went blind by mid-day. These tests pin the three fixes:
incremental refreshes, cache preservation on a partial refresh, and pacing the
scheduled refresh to the UTC reset.
"""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

from weather_trader.config import Settings
from weather_trader.domain.models import StationMetadata
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.weather import OpenMeteoEnsembleProvider

NOW = datetime(2026, 11, 23, 12, tzinfo=UTC)
TODAY = date(2026, 11, 23)
TOMORROW = date(2026, 11, 24)
STATIONS = ("KAAA", "KBBB", "KCCC")


def _provider(calls: list[list[str]]) -> OpenMeteoEnsembleProvider:
    provider = OpenMeteoEnsembleProvider(
        max_bias_celsius=Decimal(3), daily_weighted_call_budget=9000
    )
    hourly = {
        "time": ["2026-11-23T12:00", "2026-11-24T12:00"],
        "temperature_2m_member01_icon_seamless_eps": [25, 26],
    }

    async def fake_payload(params):
        locations = params["latitude"].split(",")
        calls.append(locations)
        provider.weighted_calls_today += len(locations) * 4
        return [{"hourly": hourly} for _ in locations]

    provider._request_payload = fake_payload  # type: ignore[method-assign]
    return provider


def _runtime(provider: OpenMeteoEnsembleProvider) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(
        execution_mode="paper", paper_forecast_refresh_seconds=1800
    )
    runtime._forecast = provider
    runtime._forecast_cache = {}
    runtime._forecast_attempted_station_ids = set()
    runtime._forecast_refreshed_at = None
    runtime._forecast_full_refresh_cost = 0
    runtime._paper_entry_inputs_revision = 0
    runtime._paper_pending_entry_station_ids = set()
    runtime._paper_forecast_refresh_error = None
    runtime._paper_forecast_refresh_ms = None
    runtime._station_metadata_cache = {
        station_id: StationMetadata(
            station_id=station_id,
            name=station_id,
            latitude=Decimal(10 + index),
            longitude=Decimal(20 + index),
        )
        for index, station_id in enumerate(STATIONS)
    }
    runtime._weather = SimpleNamespace()
    runtime._read_model = SimpleNamespace(specs={})
    runtime._active_forecast_stations = lambda now: {
        (station_id, day): "UTC"
        for station_id in STATIONS
        for day in (TODAY, TOMORROW)
    }
    runtime._extrema = lambda station_id, timezone, day: SimpleNamespace(
        maximum_celsius=Decimal(25),
        minimum_celsius=Decimal(20),
        latest_temperature_celsius=Decimal(25),
    )
    return runtime


def test_full_refresh_pays_one_coordinate_per_station() -> None:
    calls: list[list[str]] = []
    runtime = _runtime(_provider(calls))

    asyncio.run(runtime._refresh_forecasts(NOW))

    assert sum(len(call) for call in calls) == 3  # not 6
    assert len(runtime._forecast_cache) == 6  # today + tomorrow per station
    assert runtime._forecast_full_refresh_cost == 3 * 4
    assert runtime._forecast_refreshed_at == NOW


def test_incremental_refresh_downloads_only_the_new_station() -> None:
    calls: list[list[str]] = []
    runtime = _runtime(_provider(calls))
    asyncio.run(runtime._refresh_forecasts(NOW))
    calls.clear()
    later = NOW.replace(minute=10)

    asyncio.run(runtime._refresh_forecasts(later, station_ids={"KBBB"}))

    assert calls == [["11"]]  # KBBB's latitude only
    # Other stations keep their cached forecasts and the schedule is untouched.
    assert len(runtime._forecast_cache) == 6
    assert runtime._forecast_refreshed_at == NOW


def test_scheduled_refresh_stretches_to_last_until_the_utc_reset() -> None:
    runtime = _runtime(_provider([]))
    runtime._forecast_full_refresh_cost = 200

    # Fresh budget at noon UTC: 9000*0.9/200 = 40 refreshes over 12 h -> 1080 s,
    # below the configured floor, so the floor wins.
    assert runtime._forecast_refresh_interval_seconds(NOW) == 1800

    # Most of the budget already spent: 1000*0.9/200 = 4.5 refreshes in 12 h.
    runtime._forecast.restore_usage(
        {"utc_date": datetime.now(UTC).date().isoformat(), "weighted_calls": 8000}
    )
    runtime._forecast._weighted_call_date = NOW.date()
    interval = runtime._forecast_refresh_interval_seconds(NOW)
    assert interval == 12 * 3600 / 4.5

    # Not even one refresh left: wait for the reset instead of failing all day.
    runtime._forecast.weighted_calls_today = 8950
    assert runtime._forecast_refresh_interval_seconds(NOW) == 12 * 3600


def test_only_running_day_keys_count_as_attempted() -> None:
    """2026-11-23 review: tomorrow's keys were marked attempted, so at local
    midnight the new day never triggered an incremental refresh and kept
    yesterday's "tomorrow" projection (no observed merge, stale bias)."""

    runtime = _runtime(_provider([]))

    asyncio.run(runtime._refresh_forecasts(NOW))

    assert runtime._forecast_attempted_station_ids == {
        (station_id, TODAY) for station_id in STATIONS
    }


def test_pacing_is_measured_from_the_last_full_refresh() -> None:
    """Recomputing against a shrinking day fired refreshes early and drained
    the holdback; the interval must be fixed once a refresh has happened."""

    runtime = _runtime(_provider([]))
    runtime._forecast_full_refresh_cost = 200
    runtime._forecast.weighted_calls_today = 9000 - 1000
    runtime._forecast._weighted_call_date = NOW.date()
    runtime._forecast_refreshed_at = NOW  # 12 h before the UTC reset
    expected = 12 * 3600 / 4.5

    later = NOW.replace(hour=20)
    assert runtime._forecast_refresh_interval_seconds(NOW) == expected
    assert runtime._forecast_refresh_interval_seconds(later) == expected

    # Under one refresh of budget left: the next one waits for the reset.
    runtime._forecast.weighted_calls_today = 8950
    assert runtime._forecast_refresh_interval_seconds(later) == 12 * 3600


def test_forecast_observed_extremes_use_the_contract_rows() -> None:
    """2026-11-23 review: members were merged with the blended extremes
    (SPECI, five-minute rows) of routine-METAR markets."""

    runtime = _runtime(_provider([]))
    runtime._read_model = SimpleNamespace(
        specs={
            "m": SimpleNamespace(
                station_id="KAAA",
                local_date=TODAY,
                routine_metar_only=True,
                hourly_data_only=True,
            )
        }
    )
    calls: list[tuple[str, dict[str, bool]]] = []

    def recording_extrema(station_id, timezone, day, **kwargs):
        calls.append((station_id, kwargs))
        return SimpleNamespace(
            maximum_celsius=Decimal(25),
            minimum_celsius=Decimal(20),
            latest_temperature_celsius=Decimal(25),
        )

    runtime._extrema = recording_extrema

    asyncio.run(runtime._refresh_forecasts(NOW))

    kaaa = {tuple(sorted(kwargs.items())) for station, kwargs in calls if station == "KAAA"}
    assert kaaa == {(("hourly_only", False), ("routine_metar", True))}
    other = {tuple(sorted(kwargs.items())) for station, kwargs in calls if station == "KBBB"}
    assert other == {()}
