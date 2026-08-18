from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weather_trader.domain.models import Observation


@dataclass(frozen=True)
class DailyStationState:
    station_id: str
    local_date: date
    timezone: str
    current_temperature_celsius: Decimal
    daily_maximum_celsius: Decimal
    maximum_observed_at: datetime
    latest_observed_at: datetime
    latest_received_at: datetime
    freshness_seconds: int
    observation_count: int


class DailyMaximumTracker:
    """Computes the daily maximum using only observations received by a decision time."""

    def build(
        self,
        station_id: str,
        timezone: str,
        local_date: date,
        observations: list[Observation],
        as_of: datetime | None = None,
    ) -> DailyStationState | None:
        decision_time = as_of or datetime.now(UTC)
        tz = ZoneInfo(timezone)
        eligible = [
            item
            for item in observations
            if item.received_at <= decision_time
            and item.observed_at.astimezone(tz).date() == local_date
        ]
        if not eligible:
            return None
        latest = max(eligible, key=lambda item: item.observed_at)
        maximum = max(
            eligible, key=lambda item: (item.temperature_celsius, item.observed_at)
        )
        freshness = max(0, int((decision_time - latest.received_at).total_seconds()))
        return DailyStationState(
            station_id=station_id,
            local_date=local_date,
            timezone=timezone,
            current_temperature_celsius=latest.temperature_celsius,
            daily_maximum_celsius=maximum.temperature_celsius,
            maximum_observed_at=maximum.observed_at,
            latest_observed_at=latest.observed_at,
            latest_received_at=latest.received_at,
            freshness_seconds=freshness,
            observation_count=len(eligible),
        )
