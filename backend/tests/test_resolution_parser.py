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
