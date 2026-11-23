from datetime import date
from decimal import Decimal

from weather_trader.domain.models import RoundingMethod, StationType
from weather_trader.resolution_rules import ResolutionRulesParser


def test_wunderground_icao_market_is_interpreted_deterministically() -> None:
    rules = """This market will resolve based on the highest temperature recorded at the
    Shanghai Pudong International Airport Station in degrees Celsius on 7 Aug '26.
    The resolution source is https://www.wunderground.com/history/daily/cn/shanghai/ZSPD.
    The source measures temperatures to whole degrees Celsius."""
    spec = ResolutionRulesParser().parse(
        market_id="123",
        question="Will the highest temperature in Shanghai be 35°C on August 7?",
        rules=rules,
        resolution_source=None,
        primary_source_accessible=True,
    )
    assert spec.station_id == "ZSPD"
    assert spec.station_type is StationType.ICAO
    assert spec.local_date == date(2026, 8, 7)
    assert spec.timezone == "Asia/Shanghai"
    assert spec.rounding_method is RoundingMethod.REPORTED_INTEGER
    assert spec.confidence == Decimal("1.00")
    assert spec.trade_allowed is True


def test_unknown_station_is_always_no_trade() -> None:
    rules = "The source is the Hong Kong Observatory and it reports Celsius to one decimal place."
    spec = ResolutionRulesParser().parse(
        market_id="123",
        question="Highest temperature in Hong Kong on August 7?",
        rules=rules,
        resolution_source=None,
    )
    assert spec.trade_allowed is False
    assert "station_id_unknown" in spec.ambiguities
    assert "rounding_method_unknown" in spec.ambiguities


def test_noaa_provider_name_does_not_hide_station_query_parameter() -> None:
    rules = """This market resolves to the highest temperature recorded by NOAA at
    Ben Gurion International Airport in degrees Celsius. The source is
    https://www.weather.gov/wrh/timeseries?site=LLBG and reports whole degrees Celsius."""

    spec = ResolutionRulesParser().parse(
        market_id="tel-aviv",
        question="Will the highest temperature in Tel Aviv be 33°C on August 10?",
        rules=rules,
        resolution_source="https://www.weather.gov/wrh/timeseries?site=LLBG",
        primary_source_accessible=True,
    )

    assert spec.station_id == "LLBG"
    assert spec.station_type is StationType.ICAO
    assert spec.timezone == "Asia/Jerusalem"
    assert spec.trade_allowed is True


def test_lowercase_site_parameter_still_identifies_the_station() -> None:
    rules = """This market will resolve to the temperature range that contains the lowest
    temperature recorded by NOAA at the Taipei Songshan Airport Station in degrees Celsius
    on 24 Aug '26, available here: https://www.weather.gov/wrh/timeseries?site=rcss
    The resolution source for this market measures temperatures to whole degrees Celsius."""

    spec = ResolutionRulesParser().parse(
        market_id="taipei-low",
        question="Will the lowest temperature in Taipei be 22°C on August 24?",
        rules=rules,
        resolution_source="https://www.weather.gov/wrh/timeseries?site=rcss",
        primary_source_accessible=True,
    )

    assert spec.station_id == "RCSS"
    assert spec.station_type is StationType.ICAO
    assert "station_id_unknown" not in spec.ambiguities


def test_parenthesized_city_and_new_independent_city_timezones_are_supported() -> None:
    cases = (
        ("Seoul (Incheon)", "RKSI", "Asia/Seoul"),
        ("Busan", "RKPK", "Asia/Seoul"),
        ("Tokyo", "RJTT", "Asia/Tokyo"),
        ("Manila", "RPLL", "Asia/Manila"),
    )

    for city, station_id, timezone in cases:
        spec = ResolutionRulesParser().parse(
            market_id=city,
            question=f"Will the highest temperature in {city} be 30°C on August 10?",
            rules=(
                f"Temperature at {station_id} in degrees Celsius. "
                "The source reports whole degrees Celsius."
            ),
            resolution_source=f"https://example.test/{station_id}",
            primary_source_accessible=True,
        )

        assert spec.city == city
        assert spec.station_id == station_id
        assert spec.timezone == timezone
        assert spec.trade_allowed is True


def test_reference_city_timezones_are_supported() -> None:
    cases = (
        ("Singapore", "WSSS", "Asia/Singapore"),
        ("Chongqing", "ZUCK", "Asia/Shanghai"),
        ("Chengdu", "ZUUU", "Asia/Shanghai"),
        ("Qingdao", "ZSQD", "Asia/Shanghai"),
        ("Wellington", "NZWN", "Pacific/Auckland"),
    )

    for city, station_id, timezone in cases:
        spec = ResolutionRulesParser().parse(
            market_id=city,
            question=f"Will the highest temperature in {city} be 30°C on August 16?",
            rules=(
                f"Temperature at {station_id} in degrees Celsius. "
                "The source reports whole degrees Celsius."
            ),
            resolution_source=f"https://example.test/{station_id}",
            primary_source_accessible=True,
        )

        assert spec.station_id == station_id
        assert spec.timezone == timezone
        assert spec.trade_allowed is True


def test_london_timezone_is_supported() -> None:
    """London had a live 66-market tier (same size as Paris/Madrid) sitting
    entirely NO_TRADE'd on `timezone_ambiguous` -- `london` was simply
    missing from CITY_TIMEZONES, not a real rules ambiguity: station_id
    (EGLC) already resolved cleanly, only the timezone lookup failed.
    """

    spec = ResolutionRulesParser().parse(
        market_id="london",
        question="Will the lowest temperature in London be 12°C or below on September 4?",
        rules=(
            "This market will resolve to the temperature range that contains the "
            "lowest temperature recorded by NOAA at the London City Airport "
            "Station in degrees Celsius on 4 Sep '26, available here: "
            "https://www.weather.gov/wrh/timeseries?site=eglc. The source "
            "reports whole degrees Celsius."
        ),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=eglc",
        primary_source_accessible=True,
    )

    assert spec.station_id == "EGLC"
    assert spec.timezone == "Europe/London"
    assert spec.ambiguities == ()
    assert spec.trade_allowed is True


def test_hourly_data_clause_is_detected_and_absent_by_default() -> None:
    parser = ResolutionRulesParser({"www.weather.gov"})
    hourly_rules = (
        "This market will resolve to the temperature range that contains the "
        "highest temperature recorded by NOAA at the Austin-Bergstrom "
        "International Airport Station in degrees Fahrenheit on 31 Aug '26.\n"
        "This market will resolve off of the Hourly Data provided using the "
        '"Show Hourly Data" button.\n'
        "https://www.weather.gov/wrh/timeseries?site=kaus"
    )
    plain_rules = (
        "This market will resolve to the temperature range that contains the "
        "lowest temperature recorded by NOAA at the Wellington Intl Airport "
        "Station in degrees Celsius on 1 Sep '26, specifically the lowest "
        'reading under the "Temp" column for all times on this day.\n'
        "https://www.weather.gov/wrh/timeseries?site=nzwn"
    )

    hourly = parser.parse(
        market_id="austin",
        question="Will the highest temperature in Austin be between 98-99°F on August 31?",
        rules=hourly_rules,
        resolution_source="https://www.weather.gov/wrh/timeseries?site=kaus",
    )
    plain = parser.parse(
        market_id="wellington",
        question="Will the lowest temperature in Wellington be 7°C on September 1?",
        rules=plain_rules,
        resolution_source="https://www.weather.gov/wrh/timeseries?site=nzwn",
    )

    assert hourly.hourly_data_only is True
    assert plain.hourly_data_only is False
    assert hourly.resolution_basis_conflict is False
    assert plain.resolution_basis_conflict is False


def test_rules_naming_both_a_daily_extract_and_the_hourly_view_conflict() -> None:
    parser = ResolutionRulesParser({"www.weather.gov"})
    conflicting_rules = (
        "This market will resolve to the temperature range that contains the "
        "highest temperature recorded by NOAA at the Seattle-Tacoma "
        "International Airport Station in degrees Fahrenheit on 2 Sep '26, "
        "using the official Daily Observations for the day.\n"
        "This market will resolve off of the Hourly Data provided using the "
        '"Show Hourly Data" button.\n'
        "https://www.weather.gov/wrh/timeseries?site=ksea"
    )

    spec = parser.parse(
        market_id="seattle",
        question="Will the highest temperature in Seattle be between 68-69°F on September 2?",
        rules=conflicting_rules,
        resolution_source="https://www.weather.gov/wrh/timeseries?site=ksea",
    )

    assert spec.official_daily_report_required is True
    assert spec.hourly_data_only is True
    assert spec.resolution_basis_conflict is True


_METAR_RULES = """This market will resolve to the temperature range that contains the highest temperature reported at LaGuardia Airport (KLGA) on 14 Nov '26.

The qualifying value is the highest temperature reported in the hourly temperature remark of any routine (METAR) observation for LaGuardia Airport (KLGA) on that date, in tenths of a degree Celsius as reported. A report whose line begins with SPECI is a special observation and does not count.

The hourly temperature remark is the group beginning with the letter T followed by exactly eight digits. T01390133 is 13.9°C; T10171022 is −1.7°C.

If a routine observation does not carry the hourly temperature remark, the temperature group in the body of that observation governs for that observation, in whole degrees Celsius as reported.

Each market in this event states its range in whole degrees {unit}. {conversion}

The resolution source for this market will be the routine observations for LaGuardia Airport (KLGA) published here:
https://aviationweather.gov/api/data/metar?ids=KLGA&format=raw&date=2026-11-15T08:00:00Z&hours=30"""

_F_CONVERSION = (
    "The qualifying value is converted using °F = °C × 9/5 + 32 and rounded to the nearest "
    "whole degree, with a value ending in exactly half rounded up to the next higher whole degree."
)
_C_CONVERSION = (
    "The qualifying value is rounded to the nearest whole degree, with a value ending in "
    "exactly half rounded up to the next higher whole degree."
)


def _parse_metar_rules(unit: str, conversion: str, question: str):  # type: ignore[no-untyped-def]
    return ResolutionRulesParser().parse(
        market_id="6983012",
        question=question,
        rules=_METAR_RULES.format(unit=unit, conversion=conversion),
        resolution_source="https://aviationweather.gov/api/data/metar?ids=KLGA&format=raw&date=2026-11-15T08:00:00Z&hours=30",
        primary_source_accessible=True,
    )


def test_metar_remark_rules_take_the_market_unit_not_the_celsius_examples() -> None:
    spec = _parse_metar_rules(
        "Fahrenheit",
        _F_CONVERSION,
        "Will the highest temperature in New York City be between 38-39°F on November 14?",
    )
    assert spec.unit == "F"
    assert spec.rounding_method is RoundingMethod.NEAREST_INTEGER
    assert spec.routine_metar_only is True
    assert spec.hourly_data_only is False
    assert spec.station_id == "KLGA"
    assert spec.timezone == "America/New_York"
    assert spec.local_date == date(2026, 11, 14)
    assert spec.trade_allowed is True


def test_metar_remark_rules_in_celsius() -> None:
    spec = _parse_metar_rules(
        "Celsius",
        _C_CONVERSION,
        "Will the highest temperature in London be 12°C on November 14?",
    )
    assert spec.unit == "C"
    assert spec.rounding_method is RoundingMethod.NEAREST_INTEGER
    assert spec.routine_metar_only is True


def test_older_rules_are_not_routine_metar_only() -> None:
    spec = ResolutionRulesParser().parse(
        market_id="1",
        question="Will the highest temperature in Shanghai be 35°C on August 7?",
        rules="Shanghai Pudong International Airport Station ZSPD in degrees Celsius. "
        "https://www.wunderground.com/history/daily/cn/shanghai/ZSPD whole degrees Celsius.",
        resolution_source=None,
        primary_source_accessible=True,
    )
    assert spec.routine_metar_only is False


def test_a_yearless_question_takes_the_year_nearest_today(monkeypatch) -> None:
    """2026-11-23 review: the current year alone read "January 1" as last
    January on Dec 31, and "December 31" as next December on Jan 1."""

    import weather_trader.resolution_rules.parser as parser_module

    parser = ResolutionRulesParser()
    monkeypatch.setattr(parser_module, "_utc_today", lambda: date(2026, 12, 31))
    assert parser._extract_date("Will it be 8°C on January 1?") == date(2027, 1, 1)
    assert parser._extract_date("Will it be 8°C on December 31?") == date(2026, 12, 31)
    monkeypatch.setattr(parser_module, "_utc_today", lambda: date(2027, 1, 1))
    assert parser._extract_date("Will it be 8°C on December 31?") == date(2026, 12, 31)
    monkeypatch.setattr(parser_module, "_utc_today", lambda: date(2026, 11, 23))
    assert parser._extract_date("Will it be 8°C on November 24?") == date(2026, 11, 24)
