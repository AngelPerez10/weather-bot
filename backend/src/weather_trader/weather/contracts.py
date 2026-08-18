from __future__ import annotations

from datetime import date
from typing import Protocol

from weather_trader.domain.models import Observation, StationMetadata


class WeatherProvider(Protocol):
    """Every provider preserves raw data; only the market's source can resolve it."""

    async def latest_observation(self, station_id: str) -> Observation: ...

    async def observations_for_day(
        self, station_id: str, local_date: date
    ) -> list[Observation]: ...

    async def station_metadata(self, station_id: str) -> StationMetadata: ...
