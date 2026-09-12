from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

from weather_trader.domain.models import Observation

from .aviation_weather import WeatherProviderError
from .metar_text import decode_temperature_celsius


class CheckWxObservationProvider:
    """Low-latency METAR accelerator with NOAA/AWC kept as the fallback.

    CheckWX can return the latest report for up to 25 ICAO stations in one
    request. Only the auditable raw METAR is trusted here; temperature is
    decoded locally so a vendor-specific current-conditions value can never
    become resolution evidence.
    """

    name = "checkwx_metar"
    _station_chunk_size = 25
    _max_chunk_attempts = 2
    # CheckWX bills per request, so the runtime spreads its calls across the
    # configured daily quota instead of polling on a fixed interval.
    daily_request_budget: int | None = None

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.checkwx.com",
        station_limit: int = 25,
        daily_request_budget: int | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("CheckWX API key cannot be empty")
        self._api_key = api_key
        self.station_limit = max(1, station_limit)
        self.daily_request_budget = daily_request_budget
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={
                "User-Agent": "weather-trader/0.1",
            },
            timeout=5,
        )
        self._owns_client = client is None
        self.request_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def latest_observations_for_stations(
        self, station_ids: list[str]
    ) -> list[Observation]:
        normalized = sorted({self._icao(station_id) for station_id in station_ids})
        if not normalized:
            return []
        chunks = [
            normalized[offset : offset + self._station_chunk_size]
            for offset in range(0, len(normalized), self._station_chunk_size)
        ]
        semaphore = asyncio.Semaphore(2)

        async def fetch(chunk: list[str]) -> list[Observation]:
            last_error: Exception | None = None
            for attempt in range(self._max_chunk_attempts):
                try:
                    async with semaphore:
                        return await self._fetch_chunk(chunk)
                except (WeatherProviderError, httpx.RequestError) as exc:
                    last_error = exc
                    if attempt + 1 < self._max_chunk_attempts:
                        await asyncio.sleep(0.25 * (2**attempt))
            raise WeatherProviderError(
                f"{self.name} exhausted retries for {len(chunk)} stations"
            ) from last_error

        results = await asyncio.gather(
            *(fetch(chunk) for chunk in chunks), return_exceptions=True
        )
        observations = [
            observation
            for result in results
            if isinstance(result, list)
            for observation in result
        ]
        if not observations and any(
            isinstance(result, BaseException) for result in results
        ):
            raise WeatherProviderError(f"{self.name} did not return any station batch")
        return observations

    async def _fetch_chunk(self, station_ids: list[str]) -> list[Observation]:
        self.request_count += 1
        response = await self._client.get(
            f"/v2/metar/{','.join(station_ids)}/short",
            headers={"X-API-Key": self._api_key},
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise WeatherProviderError(
                f"{self.name} request failed: {error.response.status_code}"
            ) from error
        try:
            payload = response.json()
        except ValueError as error:
            raise WeatherProviderError(f"{self.name} returned invalid JSON") from error
        records = payload.get("data", []) if isinstance(payload, Mapping) else []
        received_at = datetime.now(UTC)
        observations: list[Observation] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            try:
                observation = self._observation(record, received_at)
            except WeatherProviderError:
                continue
            if observation is not None:
                observations.append(observation)
        return observations

    def _observation(
        self, record: Mapping[str, Any], received_at: datetime
    ) -> Observation | None:
        raw_report = str(record.get("raw_text") or "").strip()
        observed_at = self._timestamp(record.get("observed"))
        if not raw_report or observed_at is None:
            return None
        station_id = self._icao(str(record.get("icao") or ""))
        temperature = self._temperature_celsius(raw_report)
        if temperature is None:
            return None
        report_type = raw_report.split(maxsplit=1)[0].upper()
        flags: list[str] = []
        if " COR " in f" {raw_report.upper()} ":
            flags.append("correction")
        return Observation(
            station_id=station_id,
            observed_at=observed_at,
            received_at=received_at,
            temperature_original=temperature,
            original_unit="C",
            temperature_celsius=temperature,
            source=self.name,
            report_type=report_type,
            raw_report=raw_report,
            quality_flags=tuple(flags),
            corrected="correction" in flags,
            # Coded METAR/SPECI text is the official report the resolution
            # page's hourly view keeps, never an interim five-minute reading.
            hourly_report=True,
        )

    def requests_per_refresh(self, station_count: int) -> int:
        chunk = self._station_chunk_size
        return max(1, -(-station_count // chunk))

    @classmethod
    def _temperature_celsius(cls, raw_report: str) -> Decimal | None:
        return decode_temperature_celsius(raw_report)

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        return (
            parsed.replace(tzinfo=UTC)
            if parsed.tzinfo is None
            else parsed.astimezone(UTC)
        )

    @staticmethod
    def _icao(station_id: str) -> str:
        normalized = station_id.strip().upper()
        if len(normalized) != 4 or not normalized.isalpha():
            raise WeatherProviderError(
                "CheckWX provider requires a four-letter ICAO station ID"
            )
        return normalized
