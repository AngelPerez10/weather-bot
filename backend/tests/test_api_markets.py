from datetime import date

from weather_trader.api.app import market_rows_for_date
from weather_trader.api.store import ReadModel
from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec


def market_pair(
    market_id: str, target_date: date
) -> tuple[DiscoveredMarket, ResolutionSpec]:
    rules = f"Highest temperature in Test City on {target_date.isoformat()} at KAAA."
    market = DiscoveredMarket(
        market_id=market_id,
        condition_id=f"condition-{market_id}",
        event_id=f"event-{market_id}",
        slug=f"temperature-{market_id}",
        question=rules,
        description=rules,
        resolution_source="https://example.com/weather",
        outcomes=(),
        restricted=False,
        accepting_orders=True,
        rule_hash=f"hash-{market_id}",
        status="NO_TRADE",
    )
    spec = ResolutionSpec(
        market_id=market_id,
        city="Test City",
        station_id="KAAA",
        station_type="ICAO",
        resolution_source="https://example.com/weather",
        timezone="America/Chicago",
        local_date=target_date,
        unit="F",
        rounding_method="nearest_integer",
        confidence="1",
        original_rules=rules,
        rules_hash=f"hash-{market_id}",
    )
    return market, spec


def test_market_rows_filter_by_resolution_target_date() -> None:
    read_model = ReadModel()
    read_model.replace(
        [
            market_pair("today", date(2026, 8, 7)),
            market_pair("tomorrow", date(2026, 8, 8)),
        ]
    )

    rows = market_rows_for_date(read_model, date(2026, 8, 7))

    assert [row["market_id"] for row in rows] == ["today"]
    resolution_spec = rows[0]["resolution_spec"]
    assert isinstance(resolution_spec, dict)
    assert resolution_spec["local_date"] == "2026-08-07"


def test_market_rows_without_date_keeps_full_catalog() -> None:
    read_model = ReadModel()
    read_model.replace(
        [
            market_pair("today", date(2026, 8, 7)),
            market_pair("tomorrow", date(2026, 8, 8)),
        ]
    )

    assert len(market_rows_for_date(read_model, None)) == 2
