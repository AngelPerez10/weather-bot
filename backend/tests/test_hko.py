"""Hong Kong Observatory markets: rules, bins, open-data rows and sealing."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.domain.models import ResolutionSpec, RoundingMethod
from weather_trader.resolution_rules import ResolutionRulesParser
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.weather import WeatherProviderError
from weather_trader.weather.hko import HKO_STATION_ID, HkoObservationProvider

HIGH_RULES = (
    "This market will resolve to the temperature range that contains the highest temperature "
    "recorded by the Hong Kong Observatory in degrees Celsius on 16 Nov '26.\n\n"
    'The resolution source for this market will be information from the Hong Kong Observatory, '
    'specifically the "Absolute Daily Max (deg. C)" the specified date once information is '
    'finalized in the relevant "Daily Extract", available here: '
    "https://www.weather.gov.hk/en/cis/climat.htm\n\n"
    "The resolution source for this market measures temperatures in Celsius to one decimal "
    "place (eg, 9.1°C)."
)
LOW_RULES = HIGH_RULES.replace("highest", "lowest").replace("Absolute Daily Max", "Absolute Daily Min")
SOURCE = "https://www.weather.gov.hk/en/cis/climat.htm"

CURRENT_CSV = (
    "Date time,Automatic Weather Station,Air Temperature(degree Celsius)\n"
    "202611170920,Chek Lap Kok,27.3\n"
    "202611170920,HK Observatory,25.5\n"
)
EXTREMES_CSV = (
    "Date time,Automatic Weather Station,Maximum Air Temperature Since Midnight(degree Celsius),"
    "Minimum Air Temperature Since Midnight(degree Celsius)\n"
    "202611170920,Chek Lap Kok,27.3,25.0\n"
    "202611170920,HK Observatory,25.9,24.4\n"
)
RECEIVED = datetime(2026, 11, 17, 1, 21, tzinfo=UTC)


def _parse(question: str, rules: str, host_ok: bool = True) -> ResolutionSpec:
    parser = ResolutionRulesParser(["www.weather.gov.hk"] if host_ok else ["aviationweather.gov"])
    return parser.parse(
        market_id="1",
        question=question,
        rules=rules,
        resolution_source=SOURCE,
        primary_source_accessible=True,
    )


def test_hong_kong_rules_resolve_to_the_observatory_with_floor_bins() -> None:
    for question, rules in (
        ("Will the highest temperature in Hong Kong be 21°C or below on November 17?", HIGH_RULES),
        ("Will the lowest temperature in Hong Kong be 18°C or below on November 17?", LOW_RULES),
    ):
        spec = _parse(question, rules)
        assert spec.station_id == HKO_STATION_ID
        assert spec.rounding_method is RoundingMethod.FLOOR
        assert spec.unit == "C" and spec.timezone == "Asia/Hong_Kong"
        assert spec.ambiguities == ()
        assert spec.trade_allowed is True


def test_the_observatory_still_fails_closed_when_its_host_is_not_allowed() -> None:
    spec = _parse(
        "Will the highest temperature in Hong Kong be 21°C or below on November 17?",
        HIGH_RULES,
        host_ok=False,
    )
    assert "resolution_source_host_not_allowed" in spec.ambiguities
    assert spec.trade_allowed is False


def test_an_airport_metar_market_is_not_mistaken_for_the_observatory() -> None:
    rules = (
        "Resolves to the highest temperature at Hong Kong International Airport "
        "https://www.weather.gov/wrh/timeseries?site=VHHH in degrees Celsius."
    )
    spec = ResolutionRulesParser().parse(
        market_id="2",
        question="Will the highest temperature in Hong Kong be 28°C on November 17?",
        rules=rules,
        resolution_source="https://www.weather.gov/wrh/timeseries?site=VHHH",
    )
    assert spec.station_id == "VHHH"


def test_open_data_rows_are_floored_to_the_contract_bin_and_keep_the_tenths() -> None:
    provider = HkoObservationProvider()
    rows = provider.build_observations(
        HkoObservationProvider.station_row(CURRENT_CSV),
        HkoObservationProvider.station_row(EXTREMES_CSV),
        RECEIVED,
    )
    by_kind = {row.report_type: row for row in rows}
    assert by_kind["HKO_1MIN"].temperature_celsius == Decimal(25)
    assert by_kind["HKO_1MIN"].temperature_original == Decimal("25.5")
    assert by_kind["HKO_MAX_SINCE_MIDNIGHT"].temperature_celsius == Decimal(25)  # 25.9 -> bin 25
    assert by_kind["HKO_MAX_SINCE_MIDNIGHT"].temperature_original == Decimal("25.9")
    assert by_kind["HKO_MIN_SINCE_MIDNIGHT"].temperature_celsius == Decimal(24)
    # The file stamps Hong Kong time; observed_at is UTC and the reading is newest.
    assert by_kind["HKO_1MIN"].observed_at == datetime(2026, 11, 17, 1, 20, tzinfo=UTC)
    assert max(rows, key=lambda row: row.observed_at).report_type == "HKO_1MIN"
    assert {row.station_id for row in rows} == {HKO_STATION_ID}


def test_a_sensor_outage_drops_only_the_missing_reading() -> None:
    down = CURRENT_CSV.replace("25.5", "N/A")
    rows = HkoObservationProvider().build_observations(
        HkoObservationProvider.station_row(down),
        HkoObservationProvider.station_row(EXTREMES_CSV),
        RECEIVED,
    )
    assert {row.report_type for row in rows} == {"HKO_MAX_SINCE_MIDNIGHT", "HKO_MIN_SINCE_MIDNIGHT"}
    both_down = EXTREMES_CSV.replace("25.9", "N/A").replace("24.4", "N/A")
    with pytest.raises(WeatherProviderError):
        HkoObservationProvider().build_observations(
            HkoObservationProvider.station_row(down),
            HkoObservationProvider.station_row(both_down),
            RECEIVED,
        )


def test_a_file_without_the_observatory_row_is_an_error() -> None:
    with pytest.raises(WeatherProviderError):
        HkoObservationProvider.station_row(
            "Date time,Automatic Weather Station,Air Temperature(degree Celsius)\n"
            "202611170920,Chek Lap Kok,27.3\n"
        )


@pytest.mark.asyncio
async def test_unchanged_files_are_reused_on_a_304() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("if-modified-since"))
        if request.headers.get("if-modified-since"):
            return httpx.Response(304)
        body = EXTREMES_CSV if "since_midnight" in request.url.path else CURRENT_CSV
        return httpx.Response(200, text=body, headers={"last-modified": "Tue, 17 Nov 2026 01:20:00 GMT"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = HkoObservationProvider(client=client)
    first = await provider.latest_observations(RECEIVED)
    second = await provider.latest_observations(RECEIVED)
    assert [row.temperature_celsius for row in first] == [row.temperature_celsius for row in second]
    assert seen[:2] == [None, None] and all(seen[2:])
    await client.aclose()


@pytest.mark.asyncio
async def test_a_failing_server_raises_a_provider_error() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503)))
    with pytest.raises(WeatherProviderError):
        await HkoObservationProvider(client=client).latest_observations(RECEIVED)
    await client.aclose()


def _runtime_with_observations() -> DiscoveryRuntime:
    runtime = DiscoveryRuntime(Settings(), ReadModel())
    rows = HkoObservationProvider().build_observations(
        HkoObservationProvider.station_row(CURRENT_CSV),
        HkoObservationProvider.station_row(EXTREMES_CSV),
        RECEIVED,
    )
    runtime._ingest_weather_observations(rows, RECEIVED)
    return runtime


def _spec(**overrides: object) -> ResolutionSpec:
    spec = _parse("Will the highest temperature in Hong Kong be 25°C on November 17?", HIGH_RULES)
    return spec.model_copy(update={"local_date": date(2026, 11, 17), **overrides})


def test_the_observatorys_own_rows_are_the_contract_and_agree_with_themselves() -> None:
    runtime = _runtime_with_observations()
    spec = _spec()
    secondary = runtime._secondary_extrema_by_source(HKO_STATION_ID, "Asia/Hong_Kong", spec.local_date)
    contract = runtime._contractual_extrema(spec, secondary)
    assert contract is not None
    assert contract.maximum_celsius == Decimal(25) and contract.minimum_celsius == Decimal(24)
    # Same rows on both sides: the zero-tolerance primary/secondary check cannot
    # manufacture a disagreement between two views of one instrument.
    assert secondary[0].maximum_celsius == contract.maximum_celsius
    blended = runtime._extrema(HKO_STATION_ID, "Asia/Hong_Kong", spec.local_date)
    assert blended is not None and blended.latest_temperature_celsius == Decimal(25)


def test_another_source_for_the_same_station_gives_no_contract() -> None:
    runtime = _runtime_with_observations()
    spec = _spec(resolution_source="https://www.wunderground.com/history/daily/hk/hong-kong/VHHH")
    secondary = runtime._secondary_extrema_by_source(HKO_STATION_ID, "Asia/Hong_Kong", spec.local_date)
    assert runtime._contractual_extrema(spec, secondary) is None


def test_the_observatory_id_never_reaches_the_icao_metar_providers() -> None:
    assert DiscoveryRuntime._is_icao_station("KLGA")
    assert not DiscoveryRuntime._is_icao_station(HKO_STATION_ID)
    assert not DiscoveryRuntime._is_icao_station("NOAA")


def test_the_paper_engine_accepts_the_observatory_but_not_other_short_ids() -> None:
    from weather_trader.paper import PaperTradingEngine

    complete = PaperTradingEngine._paper_spec_complete
    assert complete(_spec())
    assert not complete(_spec(station_id="ABC"))
    assert not complete(_spec(rounding_method=RoundingMethod.UNKNOWN))


@pytest.mark.asyncio
async def test_rows_carry_the_files_publication_time_not_the_receipt_time() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = EXTREMES_CSV if "since_midnight" in request.url.path else CURRENT_CSV
        return httpx.Response(200, text=body, headers={"last-modified": "Tue, 17 Nov 2026 01:20:30 GMT"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rows = await HkoObservationProvider(client=client).latest_observations(RECEIVED)
    published = datetime(2026, 11, 17, 1, 20, 30, tzinfo=UTC)
    assert {row.provider_received_at for row in rows} == {published}
    assert all(row.received_at - row.provider_received_at == RECEIVED - published for row in rows)
    await client.aclose()
