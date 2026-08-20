from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from weather_trader.domain.models import Observation

from .aviation_weather import WeatherProviderError


class WeatherCompanyObservationProvider:
    """Low-latency TWC current conditions used as a comparison/refresh trigger.

    Currents On Demand is a blended current-conditions product.  It is useful
    for detecting that a station area changed, but it is deliberately not a
    contractual replacement for Weather Underground Daily Observations.
    """

    name = "twc_currents_on_demand"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.weather.com",
        max_concurrency: int = 8,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("The Weather Company API key cannot be empty")
        self._api_key = api_key
        self._max_concurrency = max(1, max_concurrency)
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"User-Agent": "weather-trader/0.1 twc-comparison"},
            timeout=8,
        )
        self._owns_client = client is None
        self.request_count = 0
        self.success_count = 0
        self.failure_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def latest_observations_for_stations(
        self, station_ids: list[str]
    ) -> list[Observation]:
        normalized = sorted({self._icao(station_id) for station_id in station_ids})
        if not normalized:
            return []
        semaphore = asyncio.Semaphore(self._max_concurrency)

        async def fetch(station_id: str) -> Observation:
            async with semaphore:
                return await self._fetch_station(station_id)

        results = await asyncio.gather(
            *(fetch(station_id) for station_id in normalized),
            return_exceptions=True,
        )
        observations = [result for result in results if isinstance(result, Observation)]
        failures = len(results) - len(observations)
        self.failure_count += failures
        if not observations and failures:
            raise WeatherProviderError(
                f"{self.name} did not return any of {len(normalized)} stations"
            )
        return observations

    async def _fetch_station(self, station_id: str) -> Observation:
        self.request_count += 1
        try:
            response = await self._client.get(
                "/v3/wx/observations/current",
                params={
                    "icaoCode": station_id,
                    "units": "m",
                    "language": "en-US",
                    "format": "json",
                    "apiKey": self._api_key,
                },
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            status = (
                error.response.status_code
                if isinstance(error, httpx.HTTPStatusError)
                else None
            )
            suffix = f": {status}" if status is not None else ""
            raise WeatherProviderError(f"{self.name} request failed{suffix}") from error
        try:
            payload: Any = response.json()
        except ValueError as error:
            raise WeatherProviderError(f"{self.name} returned invalid JSON") from error
        record = self._record(payload)
        observation = self._observation(station_id, record, datetime.now(UTC))
        self.success_count += 1
        return observation

    @staticmethod
    def _record(payload: Any) -> Mapping[str, Any]:
        if isinstance(payload, Mapping):
            return payload
        if isinstance(payload, list) and payload and isinstance(payload[0], Mapping):
            return payload[0]
        raise WeatherProviderError("twc_currents_on_demand returned an empty response")

    @classmethod
    def _observation(
        cls,
        station_id: str,
        record: Mapping[str, Any],
        received_at: datetime,
    ) -> Observation:
        temperature = cls._decimal(record.get("temperature"))
        observed_at = cls._timestamp(record.get("validTimeUtc"))
        if temperature is None or observed_at is None:
            raise WeatherProviderError(
                "twc_currents_on_demand omitted temperature or validTimeUtc"
            )
        return Observation(
            station_id=station_id,
            observed_at=observed_at,
            received_at=received_at,
            temperature_original=temperature,
            original_unit="C",
            temperature_celsius=temperature,
            source=cls.name,
            report_type="COD",
            raw_report=(
                f"TWC COD {station_id} validTimeUtc={int(observed_at.timestamp())} "
                f"temperature={temperature}C"
            ),
            quality_flags=("blended_current", "comparison_only"),
        )

    @staticmethod
    def _decimal(value: Any) -> Decimal | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value), UTC)
            except (OverflowError, OSError, ValueError):
                return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)

    @staticmethod
    def _icao(station_id: str) -> str:
        normalized = station_id.strip().upper()
        if len(normalized) != 4 or not normalized.isalpha():
            raise WeatherProviderError(
                "The Weather Company provider requires a four-letter ICAO station ID"
            )
        return normalized
