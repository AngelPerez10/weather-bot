from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from weather_trader.domain.models import Observation
from weather_trader.weather.station_state import DailyMaximumTracker


def test_daily_maximum_excludes_data_received_after_decision() -> None:
    start = datetime(2026, 8, 7, 12, tzinfo=UTC)
    observations = [
        Observation(
            station_id="KJFK",
            observed_at=start,
            received_at=start,
            temperature_original=Decimal(30),
            original_unit="C",
            temperature_celsius=Decimal(30),
            source="test",
        ),
        Observation(
            station_id="KJFK",
            observed_at=start + timedelta(hours=1),
            received_at=start + timedelta(hours=2),
            temperature_original=Decimal(35),
            original_unit="C",
            temperature_celsius=Decimal(35),
            source="test",
        ),
    ]
    state = DailyMaximumTracker().build(
        "KJFK",
        "America/New_York",
        date(2026, 8, 7),
        observations,
        start + timedelta(hours=1, minutes=30),
    )
    assert state is not None
    assert state.daily_maximum_celsius == Decimal(30)
    assert state.observation_count == 1
