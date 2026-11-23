"""Routine-METAR markets (Nov 2026 wording): which rows may confirm them."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.domain.models import Observation, ResolutionSpec, RoundingMethod
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.weather import AviationWeatherProvider

AWC = AviationWeatherProvider.name
NOW = datetime(2026, 11, 14, 22, 0, tzinfo=UTC)


def _spec(source: str = "https://aviationweather.gov/api/data/metar?ids=KLGA&format=raw") -> ResolutionSpec:
    return ResolutionSpec(
        market_id="1",
        station_id="KLGA",
        resolution_source=source,
        timezone="America/New_York",
        local_date=date(2026, 11, 14),
        unit="F",
        rounding_method=RoundingMethod.NEAREST_INTEGER,
        routine_metar_only=True,
        confidence=Decimal(1),
        trade_allowed=True,
        original_rules="routine METAR rules",
        rules_hash="test",
    )


def _obs(hhmm: str, raw: str, *, source: str = AWC, kind: str = "METAR", temp: str = "0") -> Observation:
    at = datetime(2026, 11, 14, int(hhmm[:2]), int(hhmm[2:]), tzinfo=UTC)
    return Observation(
        station_id="KLGA",
        observed_at=at,
        received_at=at,
        temperature_original=Decimal(temp),
        original_unit="C",
        temperature_celsius=Decimal(temp),
        source=source,
        report_type=kind,
        raw_report=raw,
        hourly_report=True,
    )


def _runtime(observations: list[Observation]) -> DiscoveryRuntime:
    runtime = DiscoveryRuntime(Settings(), ReadModel())
    runtime._ingest_weather_observations(observations, NOW)
    return runtime


def test_contract_reads_the_t_group_and_ignores_speci_and_other_feeds() -> None:
    runtime = _runtime(
        [
            _obs("1551", "KLGA 141551Z 18008KT 13/06 RMK AO2 T01280056", temp="13"),
            _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK AO2 T01390056", temp="14"),
            # A SPECI with a higher reading never counts.
            _obs("1712", "SPECI KLGA 141712Z 18008KT 16/06 RMK T01610056", kind="SPECI", temp="16"),
            # Bare text from a feed that cannot label SPECI never counts either.
            _obs("1730", "KLGA 141730Z 18008KT 17/06 RMK T01720056", source="nws_tgftp_metar", temp="17"),
        ]
    )
    contract = runtime._contractual_extrema(_spec(), ())
    assert contract is not None
    assert contract.maximum_celsius == Decimal("13.9")
    assert contract.minimum_celsius == Decimal("12.8")
    assert contract.latest_confirmed_at == NOW


def test_a_bare_copy_never_replaces_the_awc_report_of_the_same_time() -> None:
    awc = _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK AO2 T01390056", temp="13.9")
    copy = _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK AO2 T01390056", source="checkwx_metar", temp="14")
    runtime = _runtime([awc, copy])
    contract = runtime._contractual_extrema(_spec(), ())
    assert contract is not None and contract.maximum_celsius == Decimal("13.9")


def test_a_secondary_receipt_cannot_refresh_the_contractual_source() -> None:
    awc = _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK T01390056", temp="13.9")
    runtime = _runtime([awc])
    later = NOW + timedelta(minutes=25)
    runtime._ingest_weather_observations([awc.model_copy(update={"source": "nws_tgftp_metar"})], later)
    contract = runtime._contractual_extrema(_spec(), ())
    assert contract is not None and contract.latest_confirmed_at == NOW
    runtime._ingest_weather_observations([awc], later)
    refreshed = runtime._contractual_extrema(_spec(), ())
    assert refreshed is not None and refreshed.latest_confirmed_at == later
    assert refreshed.latest_received_at == awc.received_at


def test_the_awc_report_replaces_an_earlier_bare_copy_but_keeps_its_arrival() -> None:
    copy = _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK AO2 T01390056", source="nws_tgftp_metar", temp="14")
    awc = _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK AO2 T01390056", temp="13.9").model_copy(
        update={"received_at": datetime(2026, 11, 14, 16, 54, tzinfo=UTC)}
    )
    runtime = _runtime([copy, awc])
    contract = runtime._contractual_extrema(_spec(), ())
    assert contract is not None and contract.maximum_celsius == Decimal("13.9")
    row = runtime._weather_cache[("KLGA", copy.observed_at)]
    assert row.source == AWC and row.received_at == copy.received_at
    assert contract.latest_received_at == awc.received_at


def test_without_an_awc_routine_report_there_is_no_contract() -> None:
    runtime = _runtime(
        [_obs("1651", "KLGA 141651Z 18008KT 14/06 RMK T01390056", source="checkwx_metar", temp="14")]
    )
    assert runtime._contractual_extrema(_spec(), ()) is None


def test_routine_wording_with_another_source_fails_closed() -> None:
    runtime = _runtime([_obs("1651", "KLGA 141651Z 18008KT 14/06 RMK T01390056", temp="13.9")])
    spec = _spec(source="https://www.weather.gov/wrh/timeseries?site=KLGA")
    assert runtime._contractual_extrema(spec, ()) is None


def test_freshness_counts_any_feed_but_value_and_source_stay_routine() -> None:
    """2026-11-23 review: freshness came from the routine row alone, so each
    hour, between :51 + 60 min and the next AWC row, every routine market
    read weather_data_stale. A newer row from any feed proves the station is
    still reporting; the contract's value and provenance do not move."""

    runtime = _runtime(
        [
            _obs("1651", "KLGA 141651Z 18008KT 14/06 RMK AO2 T01390056", temp="13.9"),
            _obs("1751", "KLGA 141751Z 18008KT 15/06 RMK AO2 T01500056",
                 source="nws_tgftp_metar", temp="15"),
        ]
    )
    contract = runtime._contractual_extrema(_spec(), ())

    assert contract is not None
    assert contract.maximum_celsius == Decimal("13.9")
    assert contract.latest_source == AWC
    assert contract.latest_observed_at == datetime(2026, 11, 14, 16, 51, tzinfo=UTC)
    assert contract.freshness_observed_at == datetime(2026, 11, 14, 17, 51, tzinfo=UTC)
