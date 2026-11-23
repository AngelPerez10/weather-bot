"""Settlement rule of the METAR-based daily temperature markets (Nov 2026 wording).

Every expected value below is quoted from the market rules themselves.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from weather_trader.weather.metar_settlement import (
    MetarReport,
    daily_extreme,
    parse_metar,
    round_half_up,
    to_market_value,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("KLGA 120051Z 18008KT 10SM 14/06 A2984 RMK AO2 T01390056 $", Decimal("13.9")),
        ("EGLC 121220Z 24010KT 9999 M01/M02 Q1012 RMK T10171022", Decimal("-1.7")),
    ],
)
def test_the_hourly_remark_gives_tenths(raw: str, expected: Decimal) -> None:
    report = parse_metar(raw, reference=datetime(2026, 11, 12, tzinfo=UTC))
    assert report is not None
    assert report.temperature_c == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("EGLC 121220Z 24010KT 9999 18/12 Q1012", Decimal(18)),
        ("UUWW 121230Z 00000MPS CAVOK M11/M17 Q1030 NOSIG", Decimal(-11)),
    ],
)
def test_without_the_remark_the_body_temperature_governs(raw: str, expected: Decimal) -> None:
    report = parse_metar(raw, reference=datetime(2026, 11, 12, tzinfo=UTC))
    assert report is not None
    assert report.temperature_c == expected


def test_a_report_without_any_temperature_is_disregarded() -> None:
    report = parse_metar(
        "KLGA 120051Z 18008KT 10SM A2984 RMK AO2 $", reference=datetime(2026, 11, 12, tzinfo=UTC)
    )
    assert report is not None
    assert report.temperature_c is None


def test_speci_is_not_routine_and_unlabelled_is_routine() -> None:
    reference = datetime(2026, 11, 12, tzinfo=UTC)
    speci = parse_metar("SPECI KLGA 120112Z 18008KT 14/06 RMK T01440056", reference=reference)
    metar = parse_metar("METAR KLGA 120151Z 18008KT 14/06 RMK T01390056", reference=reference)
    bare = parse_metar("KLGA 120251Z 18008KT 14/06 RMK T01390056", reference=reference)
    assert speci is not None and not speci.routine
    assert metar is not None and metar.routine
    assert bare is not None and bare.routine


def test_the_observation_time_comes_from_the_report_group() -> None:
    report = parse_metar(
        "METAR KLGA 010051Z 18008KT 14/06", reference=datetime(2026, 11, 30, 23, tzinfo=UTC)
    )
    assert report is not None
    assert report.observed_at == datetime(2026, 12, 1, 0, 51, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("13.9"), 14),
        (Decimal("17.4"), 17),
        (Decimal("16.5"), 17),
        (Decimal("-1.7"), -2),
        (Decimal("-8.5"), -8),
    ],
)
def test_half_rounds_up_toward_the_higher_degree(value: Decimal, expected: int) -> None:
    assert round_half_up(value) == expected


@pytest.mark.parametrize(
    ("celsius", "expected"),
    [
        (Decimal("18.3"), 65),
        (Decimal("17.8"), 64),
        (Decimal(19), 66),
        (Decimal("-22.5"), -8),
    ],
)
def test_fahrenheit_markets_convert_before_rounding(celsius: Decimal, expected: int) -> None:
    assert to_market_value(celsius, "F") == expected


def _report(hhmm: str, temp: str, *, routine: bool = True, day: int = 12) -> MetarReport:
    return MetarReport(
        observed_at=datetime(2026, 11, day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=UTC),
        routine=routine,
        temperature_c=Decimal(temp),
    )


def test_daily_extreme_uses_routine_reports_on_the_local_date() -> None:
    reports = [
        _report("0451", "20.0", day=12),  # 23:51 on Nov 11 in New York -> other date
        _report("1451", "15.0"),
        _report("1530", "16.9", routine=False),  # SPECI never counts
        _report("1651", "16.1"),
        _report("0351", "9.0", day=13),  # 22:51 on Nov 12 local
    ]
    maximum = daily_extreme(reports, "America/New_York", date(2026, 11, 12), "maximum", "C")
    minimum = daily_extreme(reports, "America/New_York", date(2026, 11, 12), "minimum", "C")
    assert maximum == 16
    assert minimum == 9


def test_daily_extreme_is_none_without_routine_reports() -> None:
    reports = [_report("1530", "16.9", routine=False)]
    assert daily_extreme(reports, "America/New_York", date(2026, 11, 12), "maximum", "F") is None


def test_a_missing_dew_point_keeps_the_temperature() -> None:
    """2026-11-23 review: ``M05///`` (ICAO) and ``05/`` (US) carry a valid
    temperature; the contract only drops a report with none at all."""

    from datetime import UTC, datetime
    from decimal import Decimal

    from weather_trader.weather.metar_settlement import parse_metar
    from weather_trader.weather.metar_text import decode_temperature_celsius

    reference = datetime(2026, 11, 23, 12, tzinfo=UTC)
    icao = "METAR UUWW 231130Z 00000MPS 9999 OVC010 M05/// Q1012 NOSIG"
    us = "METAR KLGA 231151Z 32010KT 10SM CLR 05/ A2992 RMK AO2 T0050"
    for raw, expected in ((icao, Decimal(-5)), (us, Decimal(5))):
        report = parse_metar(raw, reference=reference)
        assert report is not None and report.temperature_c == expected
        assert decode_temperature_celsius(raw) == expected
    # Still nothing when the temperature itself is missing.
    blank = "METAR UUWW 231130Z 00000MPS 9999 OVC010 ///// Q1012"
    report = parse_metar(blank, reference=reference)
    assert report is not None and report.temperature_c is None
