"""Publish-window polling: watch each station only while it is about to publish."""

from __future__ import annotations

from collections import deque
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.domain.models import Observation, ResolutionSpec, RoundingMethod
from weather_trader.runtime import DiscoveryRuntime

DAY = date(2026, 11, 17)


def _spec(station: str, market_id: str) -> ResolutionSpec:
    return ResolutionSpec(
        market_id=market_id,
        station_id=station,
        timezone="UTC",
        local_date=DAY,
        unit="C",
        rounding_method=RoundingMethod.REPORTED_INTEGER,
        confidence=Decimal(1),
        trade_allowed=True,
        original_rules="rules",
        rules_hash="h",
    )


def _runtime(stations: tuple[str, ...] = ("LFPB", "EGLC"), **settings: object) -> DiscoveryRuntime:
    model = ReadModel()
    model.specs = {str(i): _spec(station, str(i)) for i, station in enumerate(stations)}
    return DiscoveryRuntime(Settings(**settings), model)  # type: ignore[arg-type]


def _at(minute: float, hour: int = 12) -> datetime:
    return datetime(2026, 11, 17, hour, int(minute), int((minute % 1) * 60), tzinfo=UTC)


def _obs(station: str, observed_at: datetime, received_at: datetime) -> Observation:
    return Observation(
        station_id=station,
        observed_at=observed_at,
        received_at=received_at,
        temperature_original=Decimal(10),
        original_unit="C",
        temperature_celsius=Decimal(10),
        source="nws_tgftp_metar",
    )


def test_a_fresh_new_report_teaches_the_minute_it_arrived() -> None:
    runtime = _runtime()
    now = _at(52.5)
    runtime._ingest_weather_observations([_obs("LFPB", now - timedelta(minutes=4), now)], now)
    assert list(runtime._publish_minutes["LFPB"]) == [pytest.approx(52.5)]


def test_back_filled_history_and_repeats_teach_nothing() -> None:
    runtime = _runtime()
    now = _at(30)
    old = now - timedelta(hours=5)
    runtime._ingest_weather_observations([_obs("LFPB", old, now)], now)  # history fetch
    assert "LFPB" not in runtime._publish_minutes
    fresh = _obs("EGLC", now - timedelta(minutes=3), now)
    runtime._ingest_weather_observations([fresh], now)
    runtime._ingest_weather_observations([fresh], now + timedelta(seconds=15))  # same report again
    assert len(runtime._publish_minutes["EGLC"]) == 1


def test_the_observatorys_non_icao_id_is_never_learned() -> None:
    runtime = _runtime()
    now = _at(10)
    row = _obs("HKO", now - timedelta(minutes=1), now)
    runtime._ingest_weather_observations([row], now)
    assert "HKO" not in runtime._publish_minutes


@pytest.mark.parametrize(
    ("minute", "due"),
    [(48.9, False), (49.6, True), (52.0, True), (57.9, True), (58.5, False), (20.0, False)],
)
def test_a_station_is_due_only_around_its_learned_minute(minute: float, due: bool) -> None:
    runtime = _runtime(("LFPB",))
    runtime._publish_minutes["LFPB"] = deque([51.5, 52.0], maxlen=8)
    runtime._publish_minutes_seeded = True
    assert (runtime._publish_window_station_ids(_at(minute)) == ["LFPB"]) is due


def test_the_window_wraps_around_the_top_of_the_hour() -> None:
    runtime = _runtime(("LFPB",))
    runtime._publish_minutes["LFPB"] = deque([58.5, 59.0], maxlen=8)
    runtime._publish_minutes_seeded = True
    assert runtime._publish_window_station_ids(_at(1.0, hour=13)) == ["LFPB"]
    assert runtime._publish_window_station_ids(_at(10.0, hour=13)) == []


def test_two_rhythms_are_both_watched_and_the_closest_station_comes_first() -> None:
    runtime = _runtime(("LFPB", "EGLC"))
    runtime._publish_minutes["LFPB"] = deque([20.0, 50.0], maxlen=8)  # twice an hour
    runtime._publish_minutes["EGLC"] = deque([21.5, 21.0], maxlen=8)
    runtime._publish_minutes_seeded = True
    assert runtime._publish_window_station_ids(_at(51.0)) == ["LFPB"]
    assert runtime._publish_window_station_ids(_at(22.0)) == ["EGLC", "LFPB"]


def test_a_single_sample_is_not_a_rhythm_and_the_feature_can_be_switched_off() -> None:
    runtime = _runtime(("LFPB",))
    runtime._publish_minutes["LFPB"] = deque([51.5], maxlen=8)
    runtime._publish_minutes_seeded = True
    assert runtime._publish_window_station_ids(_at(52)) == []
    off = _runtime(("LFPB",), paper_hot_weather_window_enabled=False)
    off._publish_minutes["LFPB"] = deque([51.5, 52.0], maxlen=8)
    assert off._publish_window_station_ids(_at(52)) == []


def test_the_rhythm_is_rebuilt_from_the_restored_cache_after_a_restart() -> None:
    runtime = _runtime(("LFPB",))
    for hour, minute in ((9, 52), (10, 51), (11, 52)):
        received = datetime(2026, 11, 17, hour, minute, tzinfo=UTC)
        runtime._weather_cache[("LFPB", received - timedelta(minutes=4))] = _obs(
            "LFPB", received - timedelta(minutes=4), received
        )
    # A back-filled row (fetched long after it was observed) must not count.
    stale_seen = datetime(2026, 11, 17, 11, 30, tzinfo=UTC)
    runtime._weather_cache[("LFPB", stale_seen - timedelta(hours=6))] = _obs(
        "LFPB", stale_seen - timedelta(hours=6), stale_seen
    )
    assert runtime._publish_window_station_ids(_at(53.0, hour=12)) == ["LFPB"]
    assert len(runtime._publish_minutes["LFPB"]) == 3


@pytest.mark.asyncio
async def test_the_hot_lane_adds_window_stations_up_to_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    stations = ("LFPB", "EGLC", "EHAM", "EDDM")
    runtime = _runtime(stations, paper_hot_weather_window_max_stations=2)
    for station in stations:
        runtime._publish_minutes[station] = deque([51.5, 52.0], maxlen=8)
    runtime._publish_minutes_seeded = True
    seen: list[list[str]] = []

    async def capture(station_ids: list[str]) -> list[Observation]:
        seen.append(list(station_ids))
        return []

    monkeypatch.setattr(runtime, "_hot_weather_observations", capture)
    monkeypatch.setattr(runtime, "_priority_observation_station_ids", lambda now, limit=None: [])
    await runtime._refresh_hot_weather(_at(52.0))
    assert len(seen[0]) == 2 and set(seen[0]) <= set(stations)
    assert runtime._paper_hot_weather_window_station_count == 2
