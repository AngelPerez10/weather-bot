import asyncio
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx

from weather_trader.domain.models import StationMetadata
from weather_trader.weather import (
    EnsembleExtremeForecast,
    EnsembleForecastError,
    EnsembleForecastRequest,
    OpenMeteoEnsembleProvider,
)


def test_ensemble_usage_checkpoint_survives_restart_for_same_utc_day() -> None:
    provider = OpenMeteoEnsembleProvider(daily_weighted_call_budget=140_000)
    provider.weighted_calls_today = 12_345

    restored = OpenMeteoEnsembleProvider(daily_weighted_call_budget=140_000)
    restored.restore_usage(provider.usage_snapshot())

    assert restored.weighted_calls_today == 12_345
    assert restored.usage_snapshot()["utc_date"] == datetime.now(UTC).date().isoformat()


def test_ensemble_usage_checkpoint_discards_an_old_utc_day() -> None:
    provider = OpenMeteoEnsembleProvider(daily_weighted_call_budget=140_000)
    provider.restore_usage({"utc_date": "2020-01-01", "weighted_calls": 139_999})

    assert provider.weighted_calls_today == 0


def test_ensemble_projects_observed_and_bias_corrected_extremes() -> None:
    provider = OpenMeteoEnsembleProvider(max_bias_celsius=Decimal(3))
    payload = {
        "hourly": {
            "time": [
                "2026-08-08T10:00",
                "2026-08-08T11:00",
                "2026-08-08T12:00",
            ],
            "temperature_2m_member01_icon_seamless_eps": [25, 27, 28],
            "temperature_2m_member01_ncep_gefs025": [24, 26, 27],
            "temperature_2m_member01_ecmwf_ifs025_ensemble": [26, 28, 29],
        }
    }

    forecast = provider._parse(
        payload,
        station_id="LTBA",
        timezone="Europe/Istanbul",
        target_date=date(2026, 8, 8),
        now=datetime(2026, 8, 8, 7, 20, tzinfo=UTC),
        observed_maximum_celsius=Decimal(26),
        observed_minimum_celsius=Decimal(20),
        latest_temperature_celsius=Decimal(27),
    )

    assert forecast.model_count == 3
    assert forecast.member_count == 3
    assert forecast.bias_celsius == Decimal(2)
    assert forecast.member_maxima_celsius == (
        Decimal(31),
        Decimal(30),
        Decimal(29),
    )
    assert forecast.member_minima_celsius == (Decimal(20),) * 3


def test_ensemble_caps_large_station_bias_instead_of_dropping_city() -> None:
    provider = OpenMeteoEnsembleProvider(max_bias_celsius=Decimal("2.5"))
    payload = {
        "hourly": {
            "time": ["2026-08-16T10:00"],
            "temperature_2m_member01_icon_seamless_eps": [25],
            "temperature_2m_member01_ncep_gefs025": [25],
            "temperature_2m_member01_ecmwf_ifs025_ensemble": [25],
        }
    }

    forecast = provider._parse(
        payload,
        station_id="RCSS",
        timezone="Asia/Taipei",
        target_date=date(2026, 8, 16),
        now=datetime(2026, 8, 16, 2, 31, tzinfo=UTC),
        observed_maximum_celsius=Decimal(31),
        observed_minimum_celsius=Decimal(27),
        latest_temperature_celsius=Decimal(30),
    )

    assert forecast.bias_celsius == Decimal("2.5")
    assert forecast.bias_capped is True
    assert forecast.member_maxima_celsius == (Decimal(31),) * 3


def test_ensemble_resilient_batch_isolates_one_invalid_station() -> None:
    class PartiallyFailingProvider(OpenMeteoEnsembleProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, ...]] = []

        async def forecast_extremes_batch(
            self, requests: Sequence[EnsembleForecastRequest]
        ) -> dict[str, EnsembleExtremeForecast]:
            station_ids = tuple(item.station.station_id for item in requests)
            self.calls.append(station_ids)
            if "KBAD" in station_ids:
                raise EnsembleForecastError("ensemble_station_bias_too_large")
            return {
                item.station.station_id: EnsembleExtremeForecast(
                    station_id=item.station.station_id,
                    local_date=item.target_date,
                    generated_at=item.now,
                    member_maxima_celsius=(Decimal(30),) * 100,
                    member_minima_celsius=(Decimal(20),) * 100,
                    model_count=3,
                    bias_celsius=Decimal(0),
                )
                for item in requests
            }

    now = datetime(2026, 8, 10, 12, tzinfo=UTC)
    requests = [
        EnsembleForecastRequest(
            station=StationMetadata(
                station_id=station_id,
                name=station_id,
                latitude=Decimal(10),
                longitude=Decimal(20),
            ),
            timezone="UTC",
            target_date=date(2026, 8, 10),
            now=now,
            observed_maximum_celsius=Decimal(25),
            observed_minimum_celsius=Decimal(20),
            latest_temperature_celsius=Decimal(25),
        )
        for station_id in ("KAAA", "KBAD", "KCCC")
    ]
    provider = PartiallyFailingProvider()

    forecasts = asyncio.run(
        provider.forecast_extremes_resilient(requests, batch_size=5, max_concurrency=2)
    )

    assert {f.station_id for f in forecasts.values()} == {"KAAA", "KCCC"}
    assert ("KBAD",) in provider.calls


def test_ensemble_batch_does_not_redownload_valid_stations_for_parse_failure() -> None:
    class ItemIsolatingProvider(OpenMeteoEnsembleProvider):
        def __init__(self) -> None:
            super().__init__()
            self.payload_calls = 0

        async def _request_payload(self, params: dict[str, str]) -> object:
            self.payload_calls += 1
            payload = {
                "hourly": {
                    "time": ["2026-08-10T12:00"],
                    "temperature_2m_member01_icon_seamless_eps": [25],
                    "temperature_2m_member01_ncep_gefs025": [25],
                    "temperature_2m_member01_ecmwf_ifs025_ensemble": [25],
                }
            }
            return [payload for _ in params["latitude"].split(",")]

        def _parse(self, payload: dict[str, object], **kwargs: object):  # type: ignore[no-untyped-def]
            if kwargs["station_id"] == "KBAD":
                raise EnsembleForecastError("ensemble_station_bias_too_large")
            return super()._parse(payload, **kwargs)  # type: ignore[arg-type]

    now = datetime(2026, 8, 10, 12, tzinfo=UTC)
    requests = [
        EnsembleForecastRequest(
            station=StationMetadata(
                station_id=station_id,
                name=station_id,
                latitude=Decimal(10),
                longitude=Decimal(20),
            ),
            timezone="UTC",
            target_date=date(2026, 8, 10),
            now=now,
            observed_maximum_celsius=Decimal(25),
            observed_minimum_celsius=Decimal(20),
            latest_temperature_celsius=Decimal(25),
        )
        for station_id in ("KAAA", "KBAD", "KCCC")
    ]
    provider = ItemIsolatingProvider()

    forecasts = asyncio.run(
        provider.forecast_extremes_resilient(requests, batch_size=5, max_concurrency=2)
    )

    assert {f.station_id for f in forecasts.values()} == {"KAAA", "KCCC"}
    assert provider.payload_calls == 1
    assert provider.station_parse_failure_count == 1
    assert provider.last_station_errors == {
        "KBAD": "ensemble_station_bias_too_large"
    }


def test_ensemble_customer_key_is_sent_only_as_query_parameter() -> None:
    captured_query: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_query.update(dict(request.url.params))
        return httpx.Response(200, json={"ok": True})

    async def request() -> object:
        async with httpx.AsyncClient(
            base_url="https://customer-api.open-meteo.com",
            transport=httpx.MockTransport(handler),
        ) as client:
            provider = OpenMeteoEnsembleProvider(client, api_key="private-key")
            return await provider._request_payload({"latitude": "1"})

    assert asyncio.run(request()) == {"ok": True}
    assert captured_query == {"latitude": "1", "apikey": "private-key"}


def test_ensemble_requests_ai_model_land_cell_and_station_elevation() -> None:
    captured: dict[str, str] = {}

    class CapturingProvider(OpenMeteoEnsembleProvider):
        async def _request_payload(self, params: dict[str, str]) -> object:
            captured.update(params)
            return {
                "hourly": {
                    "time": ["2026-08-17T14:00"],
                    "temperature_2m_member01_icon_seamless_eps": [25],
                    "temperature_2m_member01_ncep_gefs025": [25],
                    "temperature_2m_member01_ecmwf_ifs025_ensemble": [25],
                    "temperature_2m_member01_google_weathernext2_ensemble": [25],
                }
            }

    now = datetime(2026, 8, 17, 12, tzinfo=UTC)
    request = EnsembleForecastRequest(
        station=StationMetadata(
            station_id="EDDM",
            name="Munich",
            latitude=Decimal("48.3538"),
            longitude=Decimal("11.7861"),
            elevation_meters=Decimal(453),
        ),
        timezone="Europe/Berlin",
        target_date=date(2026, 8, 17),
        now=now,
        observed_maximum_celsius=Decimal(24),
        observed_minimum_celsius=Decimal(15),
        latest_temperature_celsius=Decimal(25),
    )

    forecasts = asyncio.run(CapturingProvider().forecast_extremes_batch((request,)))

    assert next(iter(forecasts.values())).model_count == 4
    assert "google_weathernext2_ensemble" in captured["models"]
    assert captured["cell_selection"] == "land"
    assert captured["elevation"] == "453"


def test_ensemble_projects_tomorrow_whole_without_merging_todays_extremes() -> None:
    """Distribution lane (2026-09-15): a tomorrow request uses every hour of
    that day, applies the bias measured NOW against the live reading, and
    must not fold today's observed maximum/minimum into tomorrow's members."""

    provider = OpenMeteoEnsembleProvider(max_bias_celsius=Decimal(3))
    payload = {
        "hourly": {
            "time": [
                "2026-08-08T10:00", "2026-08-08T11:00",
                "2026-08-09T02:00", "2026-08-09T14:00", "2026-08-09T23:00",
            ],
            "temperature_2m_member01_icon_seamless_eps": [25, 27, 18, 31, 20],
            "temperature_2m_member01_ncep_gefs025": [24, 26, 17, 30, 19],
        }
    }
    forecast = provider._parse(
        payload,
        station_id="LTBA",
        timezone="Europe/Istanbul",
        target_date=date(2026, 8, 9),
        now=datetime(2026, 8, 8, 7, 20, tzinfo=UTC),  # 10:20 local on the 8th
        observed_maximum_celsius=Decimal(35),  # today's extremes: must be ignored
        observed_minimum_celsius=Decimal(10),
        latest_temperature_celsius=Decimal("25.5"),  # median member now = 24.5 -> bias +1
    )
    assert forecast.local_date == date(2026, 8, 9)
    # Today's +1C bias is NOT carried into tomorrow: raw members, whole day.
    assert forecast.bias_celsius == Decimal(0)
    assert forecast.member_maxima_celsius == (Decimal(31), Decimal(30))  # not 35 either
    assert forecast.member_minima_celsius == (Decimal(18), Decimal(17))  # not 10


def test_batch_keeps_today_and_tomorrow_for_the_same_station() -> None:
    """2026-09-15 regression: results keyed by station alone let tomorrow's
    forecast overwrite today's, and the forecast lane saw
    ensemble_forecast_unavailable on every live market."""

    provider = OpenMeteoEnsembleProvider(max_bias_celsius=Decimal(3))
    hourly = {
        "time": ["2026-08-08T10:00", "2026-08-08T11:00", "2026-08-09T02:00", "2026-08-09T14:00"],
        "temperature_2m_member01_icon_seamless_eps": [25, 27, 18, 31],
        "temperature_2m_member01_ncep_gefs025": [24, 26, 17, 30],
    }

    captured: list[dict[str, str]] = []

    async def fake_payload(params):
        captured.append(params)
        return [{"hourly": hourly} for _ in params["latitude"].split(",")]

    provider._request_payload = fake_payload  # type: ignore[method-assign]
    station = StationMetadata(station_id="LTBA", name="x", latitude=Decimal("41"), longitude=Decimal("28"))
    now = datetime(2026, 8, 8, 7, 20, tzinfo=UTC)
    requests = [
        EnsembleForecastRequest(station=station, timezone="Europe/Istanbul", target_date=date(2026, 8, 8), now=now,
                                observed_maximum_celsius=Decimal(26), observed_minimum_celsius=Decimal(20),
                                latest_temperature_celsius=Decimal(25)),
        EnsembleForecastRequest(station=station, timezone="Europe/Istanbul", target_date=date(2026, 8, 9), now=now,
                                observed_maximum_celsius=Decimal(26), observed_minimum_celsius=Decimal(20),
                                latest_temperature_celsius=Decimal(25)),
    ]
    results = asyncio.run(provider.forecast_extremes_batch(requests))
    assert {f.local_date for f in results.values()} == {date(2026, 8, 8), date(2026, 8, 9)}
    # 2026-11-23: today and tomorrow share ONE paid coordinate.
    assert len(captured) == 1
    assert captured[0]["latitude"] == "41"


def _request(station_id: str, target: date, now: datetime) -> EnsembleForecastRequest:
    return EnsembleForecastRequest(
        station=StationMetadata(
            station_id=station_id,
            name=station_id,
            latitude=Decimal(len(station_id)),
            longitude=Decimal(ord(station_id[-1])),
        ),
        timezone="UTC",
        target_date=target,
        now=now,
        observed_maximum_celsius=Decimal(25),
        observed_minimum_celsius=Decimal(20),
        latest_temperature_celsius=Decimal(25),
    )


def test_resilient_batches_keep_a_station_days_in_one_coordinate() -> None:
    """Batching by request split a station's today/tomorrow across two calls
    and paid for the coordinate twice; batching by coordinate never does."""

    now = datetime(2026, 8, 10, 12, tzinfo=UTC)
    hourly = {
        "time": ["2026-08-10T12:00", "2026-08-11T12:00"],
        "temperature_2m_member01_icon_seamless_eps": [25, 26],
    }
    calls: list[int] = []

    provider = OpenMeteoEnsembleProvider(max_bias_celsius=Decimal(3))

    async def fake_payload(params):
        locations = params["latitude"].split(",")
        calls.append(len(locations))
        return [{"hourly": hourly} for _ in locations]

    provider._request_payload = fake_payload  # type: ignore[method-assign]
    requests = [
        _request(station_id, target, now)
        for station_id in ("KAAA", "KBBB", "KCCC")
        for target in (date(2026, 8, 10), date(2026, 8, 11))
    ]

    results = asyncio.run(
        provider.forecast_extremes_resilient(requests, batch_size=2, max_concurrency=1)
    )

    assert len(results) == 6
    assert sorted(calls) == [1, 2]  # 3 coordinates, never 6
    assert provider.estimated_weighted_calls(requests) == 3 * 4


def test_remaining_weighted_calls_resets_on_a_new_utc_day() -> None:
    provider = OpenMeteoEnsembleProvider(daily_weighted_call_budget=9000)
    provider.restore_usage(
        {"utc_date": datetime.now(UTC).date().isoformat(), "weighted_calls": 8000}
    )
    today = datetime.now(UTC)
    assert provider.remaining_weighted_calls(today) == 1000
    tomorrow = datetime.combine(
        today.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
    )
    assert provider.remaining_weighted_calls(tomorrow) == 9000
