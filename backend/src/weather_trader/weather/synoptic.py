from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from weather_trader.domain.models import Observation

from .aviation_weather import WeatherProviderError


class SynopticObservationProvider:
    """Independent US-station corroboration, not a speed play.

    Synoptic measured 500-650s behind the observation for the same reports --
    slower than the raw METAR text pipeline this bot already runs on -- so it
    never wins the freshness race. Its value is being a genuinely separate
    feed: a second station report to agree (or disagree) with what
    noaa_aviation_weather/nws_tgftp_metar already said, which is what the
    two-source and sealed-single-source confirmation lanes actually need.
    Free-tier accounts only serve US stations.
    """

    name = "synoptic_data"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.synopticdata.com/v2",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Synoptic API key cannot be empty")
        self._api_key = api_key
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"User-Agent": "weather-trader/0.1 synoptic-corroboration"},
            timeout=10,
        )
        self._owns_client = client is None
        self._token: str | None = None
        self._token_lock = asyncio.Lock()
        self.request_count = 0
        self.success_count = 0
        self.failure_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _get_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            if self._token is not None and not force_refresh:
                return self._token
            self.request_count += 1
            try:
                response = await self._client.get(
                    "/auth", params={"apikey": self._api_key}
                )
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPError as error:
                raise WeatherProviderError(
                    f"{self.name} token exchange failed"
                ) from error
            except ValueError as error:
                raise WeatherProviderError(
                    f"{self.name} token exchange returned invalid JSON"
                ) from error
            token = payload.get("TOKEN") if isinstance(payload, dict) else None
            if not isinstance(token, str) or not token:
                raise WeatherProviderError(f"{self.name} token exchange omitted TOKEN")
            self._token = token
            return token

    async def latest_observations_for_stations(
        self, station_ids: list[str]
    ) -> list[Observation]:
        normalized = sorted({self._icao(station_id) for station_id in station_ids})
        if not normalized:
            return []
        try:
            observations = await self._fetch(normalized)
        except _AuthExpired:
            # A token can expire mid-run; one forced re-exchange covers it
            # without retrying indefinitely.
            await self._get_token(force_refresh=True)
            observations = await self._fetch(normalized)
        self.success_count += len(observations)
        self.failure_count += max(0, len(normalized) - len(observations))
        if not observations:
            raise WeatherProviderError(
                f"{self.name} did not return any of {len(normalized)} stations"
            )
        return observations

    async def _fetch(self, station_ids: list[str]) -> list[Observation]:
        token = await self._get_token()
        self.request_count += 1
        received_at = datetime.now(UTC)
        try:
            response = await self._client.get(
                "/stations/latest",
                params={
                    "stid": ",".join(station_ids),
                    "vars": "air_temp",
                    "obtimezone": "utc",
                    "within": "90",
                    "token": token,
                },
            )
        except httpx.HTTPError as error:
            raise WeatherProviderError(f"{self.name} request failed") from error
        if response.status_code == 401:
            raise _AuthExpired
        try:
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as error:
            raise WeatherProviderError(f"{self.name} request failed") from error
        except ValueError as error:
            raise WeatherProviderError(f"{self.name} returned invalid JSON") from error
        observations: list[Observation] = []
        for station in payload.get("STATION") or []:
            observation = self._observation(station, received_at)
            if observation is not None:
                observations.append(observation)
        return observations

    @classmethod
    def _observation(
        cls, station: dict[str, Any], received_at: datetime
    ) -> Observation | None:
        station_id = station.get("STID")
        record = (station.get("OBSERVATIONS") or {}).get("air_temp_value_1") or {}
        temperature = cls._decimal(record.get("value"))
        observed_at = cls._timestamp(record.get("date_time"))
        if not station_id or temperature is None or observed_at is None:
            return None
        return Observation(
            station_id=str(station_id).upper(),
            observed_at=observed_at,
            received_at=received_at,
            temperature_original=temperature,
            original_unit="C",
            temperature_celsius=temperature,
            source=cls.name,
            report_type="SYNOPTIC",
            raw_report=(
                f"SYNOPTIC {station_id} date_time={record.get('date_time')} "
                f"air_temp={temperature}C"
            ),
            quality_flags=("comparison_only",),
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
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC)

    @staticmethod
    def _icao(station_id: str) -> str:
        normalized = station_id.strip().upper()
        if len(normalized) != 4 or not normalized.isalpha():
            raise WeatherProviderError(
                "The Synoptic provider requires a four-letter ICAO station ID"
            )
        return normalized


class _AuthExpired(Exception):
    """Internal signal that the cached token needs a forced refresh."""
