import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

from weather_trader.domain.models import Observation, StationMetadata
from weather_trader.weather import AviationWeatherProvider, ObservationReconciler


async def test_noaa_provider_preserves_raw_metar_and_provider_timestamps() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/data/metar"
        assert request.url.params["ids"] == "KJFK"
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "icaoId": "KJFK",
                        # AWC files the 1651Z report under the nominal 17:00Z hour.
                        "obsTime": int(datetime(2026, 8, 7, 16, 51, tzinfo=UTC).timestamp()),
                        "reportTime": "2026-08-07T17:00:00Z",
                        "receiptTime": "2026-08-07T16:54:00Z",
                        "temp": 32.2,
                        "metarType": "METAR",
                        "rawOb": "METAR KJFK 071651Z 21010KT",
                        "qcField": 0,
                    }
                ]
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        observation = await AviationWeatherProvider(client).latest_observation("kjfk")
    assert observation.temperature_celsius == Decimal("32.2")
    # The actual observation instant, never the rounded-up nominal hour: the
    # nominal hour put every 23:51 local report into the next local day.
    assert observation.observed_at == datetime(2026, 8, 7, 16, 51, tzinfo=UTC)
    assert observation.provider_received_at == datetime(2026, 8, 7, 16, 54, tzinfo=UTC)
    assert "provider_receipt_before_observation" not in observation.quality_flags
    assert observation.raw_report == "METAR KJFK 071651Z 21010KT"
    # A coded METAR is an official report, the row an hourly-view market settles on.
    assert observation.hourly_report is True


def test_noaa_provider_chunks_and_retries_transient_failures() -> None:
    calls: list[str] = []
    # Enough stations to span more than one chunk, so the split is exercised
    # rather than assumed.
    station_ids = [
        f"K{chr(65 + index // 26)}{chr(65 + index % 26)}X" for index in range(30)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        ids = request.url.params["ids"]
        calls.append(ids)
        if len(calls) == 1:
            return httpx.Response(502)
        records = [
            {
                "icaoId": station_id,
                "reportTime": "2026-08-07T17:00:00Z",
                "temp": 20,
            }
            for station_id in ids.split(",")
        ]
        return httpx.Response(200, json={"value": records})

    async def run() -> list[Observation]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://test"
        ) as client:
            return await AviationWeatherProvider(client).observations_for_stations(
                station_ids, hours=48
            )

    observations = asyncio.run(run())

    assert len(observations) == len(station_ids)
    assert len(calls) >= 3
    assert all(len(ids.split(",")) <= 24 for ids in calls)


def test_noaa_provider_splits_persistently_failing_station_chunk() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ids = request.url.params["ids"]
        calls.append(ids)
        station_ids = ids.split(",")
        if "KBAD" in station_ids:
            return httpx.Response(502)
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "icaoId": station_id,
                        "reportTime": "2026-08-07T17:00:00Z",
                        "temp": 20,
                    }
                    for station_id in station_ids
                ]
            },
        )

    async def run() -> list[Observation]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://test"
        ) as client:
            return await AviationWeatherProvider(client).observations_for_stations(
                ["KAAA", "KBAD", "KCCC"], hours=48
            )

    observations = asyncio.run(run())

    assert {item.station_id for item in observations} == {"KAAA", "KCCC"}
    assert any(ids == "KBAD" for ids in calls)


async def test_awc_splits_a_saturated_response_and_skips_bad_rows() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ids = request.url.params["ids"]
        calls.append(ids)
        record = {"icaoId": ids.split(",")[0], "reportTime": "2026-11-19T20:51:00Z", "temp": 20}
        if "," in ids:
            return httpx.Response(200, json=[record] * 400)
        return httpx.Response(200, json=[{**record, "temp": "NaN"}, record])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://test") as client:
        observations = await AviationWeatherProvider(client).observations_for_stations(["KJFK", "KLGA"])

    assert calls[0] == "KJFK,KLGA"
    assert {row.station_id for row in observations} == {"KJFK", "KLGA"}
    assert len(observations) == 2


def test_noaa_provider_batches_station_metadata() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/data/stationinfo"
        ids = request.url.params["ids"]
        calls.append(ids)
        return httpx.Response(
            200,
            json=[
                {"icaoId": station_id, "lat": 10, "lon": 20, "elev": 30}
                for station_id in ids.split(",")
            ],
        )

    async def run() -> dict[str, StationMetadata]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://test"
        ) as client:
            return await AviationWeatherProvider(client).station_metadata_for_stations(
                ["LLBG", "LTFM", "UUWW"]
            )

    metadata = asyncio.run(run())

    assert set(metadata) == {"LLBG", "LTFM", "UUWW"}
    assert len(calls) == 1


def test_reconciler_marks_stale_corrections_and_improbable_jumps() -> None:
    start = datetime(2026, 8, 7, 12, tzinfo=UTC)
    base = Observation(
        station_id="KJFK",
        observed_at=start,
        received_at=start,
        temperature_original=Decimal(20),
        original_unit="C",
        temperature_celsius=Decimal(20),
        source="test",
    )
    correction = base.model_copy(
        update={
            "temperature_celsius": Decimal(21),
            "received_at": start + timedelta(minutes=1),
        }
    )
    stale_jump = base.model_copy(
        update={
            "observed_at": start + timedelta(minutes=2),
            "received_at": start + timedelta(minutes=30),
            "temperature_celsius": Decimal(30),
        }
    )
    result = ObservationReconciler().reconcile([base, correction, stale_jump])
    assert "correction" in result.observations[1].quality_flags
    assert result.observations[1].corrected is True
    assert {"stale", "physically_improbable_jump"} <= set(
        result.observations[2].quality_flags
    )


def test_a_single_station_over_the_row_cap_is_fetched_in_time_windows() -> None:
    """2026-11-23: half-hourly stations plus SPECIs exceed AWC's 400 rows in
    the 192 h recent-history window; one of them aborted the whole refresh
    (_MetarResponseAtLimit). The station's window is halved instead."""

    calls: list[tuple[str, str | None]] = []
    base = datetime(2026, 11, 23, 23, 0, tzinfo=UTC)

    def handler(request: httpx.Request) -> httpx.Response:
        hours = int(request.url.params["hours"])
        ending = request.url.params.get("date")
        calls.append((request.url.params["hours"], ending))
        if hours > 100:
            return httpx.Response(200, json=[{"icaoId": "EHAM", "temp": 5,
                                              "obsTime": 1}] * 400)
        end = base if ending is None else datetime.strptime(ending, "%Y%m%d_%H%M").replace(
            tzinfo=UTC
        )
        return httpx.Response(
            200,
            json=[
                {
                    "icaoId": "EHAM",
                    "temp": 5,
                    "obsTime": int((end - timedelta(minutes=30 * step)).timestamp()),
                }
                for step in range(hours * 2)
            ],
        )

    async def run() -> list[Observation]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://test"
        ) as client:
            return await AviationWeatherProvider(client).observations_for_stations(
                ["EHAM"], hours=192
            )

    observations = asyncio.run(run())

    assert ("192", None) in calls
    assert ("96", None) in calls
    assert any(hours == "96" and ending is not None for hours, ending in calls)
    assert len(observations) >= 380
    assert len({item.observed_at for item in observations}) == len(observations)
