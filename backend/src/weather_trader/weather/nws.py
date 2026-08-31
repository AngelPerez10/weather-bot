from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from weather_trader.domain.models import Observation, StationMetadata

from .aviation_weather import WeatherProviderError


class NationalWeatherServiceProvider:
    """Official NWS observation adapter for US stations; secondary unless rules name NWS."""

    name = "noaa_nws"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            base_url="https://api.weather.gov",
            headers={
                "User-Agent": "weather-trader/0.1 contact=operations@example.invalid"
            },
            timeout=10,
        )
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def latest_observation(self, station_id: str) -> Observation:
        payload = await self._get(f"/stations/{station_id.upper()}/observations/latest")
        return self._observation(payload, station_id)

    async def observations_for_day(
        self, station_id: str, local_date: date
    ) -> list[Observation]:
        start = f"{local_date.isoformat()}T00:00:00+00:00"
        end = f"{local_date.isoformat()}T23:59:59+00:00"
        payload = await self._get(
            f"/stations/{station_id.upper()}/observations", {"start": start, "end": end}
        )
        return [
            self._observation(feature, station_id)
            for feature in payload.get("features", [])
        ]

    async def station_metadata(self, station_id: str) -> StationMetadata:
        payload = await self._get(f"/stations/{station_id.upper()}")
        properties = payload.get("properties", {})
        coordinates = payload.get("geometry", {}).get("coordinates", [None, None])
        return StationMetadata(
            station_id=str(properties.get("stationIdentifier") or station_id).upper(),
            name=str(properties.get("name") or station_id),
            longitude=(
                self._decimal(coordinates[0]) if coordinates[0] is not None else None
            ),
            latitude=(
                self._decimal(coordinates[1]) if coordinates[1] is not None else None
            ),
            elevation_meters=(
                self._decimal(properties.get("elevation", {}).get("value"))
                if properties.get("elevation", {}).get("value") is not None
                else None
            ),
            source=self.name,
        )

    async def _get(
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        response = await self._client.get(path, params=params)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise WeatherProviderError(
                f"NWS request failed: {error.response.status_code}"
            ) from error
        payload: Any = response.json()
        if not isinstance(payload, dict):
            raise WeatherProviderError("NWS returned an unexpected payload")
        return payload

    def _observation(self, payload: dict[str, Any], station_id: str) -> Observation:
        properties = payload.get("properties", {})
        temperature = properties.get("temperature", {}).get("value")
        timestamp = properties.get("timestamp")
        if temperature is None or not timestamp:
            raise WeatherProviderError(
                "NWS observation has no temperature or timestamp"
            )
        observed = datetime.fromisoformat(str(timestamp)).astimezone(UTC)
        raw_message = properties.get("rawMessage")
        raw_report = str(raw_message) if raw_message else None
        return Observation(
            station_id=station_id.upper(),
            observed_at=observed,
            received_at=datetime.now(UTC),
            temperature_original=self._decimal(temperature),
            original_unit="C",
            temperature_celsius=self._decimal(temperature),
            source=self.name,
            report_type=str(properties.get("reportType") or "NWS"),
            raw_report=raw_report,
            # This endpoint streams every five-minute ASOS reading alongside
            # the scheduled reports, and only the scheduled ones carry the
            # decoded METAR text. That is the same split the resolution page's
            # "Show Hourly Data" view applies, so it is what a market settling
            # on that view is allowed to see.
            hourly_report=raw_report is not None,
        )

    @staticmethod
    def _decimal(value: Any) -> Decimal:
        return Decimal(str(value))
