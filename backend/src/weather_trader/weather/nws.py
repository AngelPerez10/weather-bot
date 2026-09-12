from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from weather_trader.domain.models import Observation, StationMetadata

from .aviation_weather import WeatherProviderError


class NationalWeatherServiceProvider:
    """Official NWS observation adapter for US stations; secondary unless rules name NWS."""

    name = "noaa_nws"
    # api.weather.gov answers a burst of per-station day queries with occasional
    # 5xx and 429s. Without a retry one transient answer left the station with no
    # contractual extrema until the next poll, and for an hourly-only market that
    # is the difference between being able to seal and not.
    _max_attempts = 3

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
        # `local_date` is a station-local calendar day, but this queries by UTC
        # instant. Every US station sits west of UTC, so local midnight-to-
        # midnight always falls partly in the UTC day before and, once the
        # station is far enough west (Pacific, Alaska), partly in the day
        # after too -- a bare `local_date 00:00-23:59Z` window went blind for
        # hours at a stretch right after UTC midnight, exactly when a station
        # like KATL (UTC-4/-5) has already started its new local day but this
        # query hadn't. Pad a full day on each side; the caller already
        # filters rows back down to the true local day in the station's own
        # timezone (`_extrema_from_observations`), so the padding only widens
        # what gets fetched, never what gets counted.
        start = f"{(local_date - timedelta(days=1)).isoformat()}T00:00:00+00:00"
        end = f"{(local_date + timedelta(days=1)).isoformat()}T23:59:59+00:00"
        payload = await self._get(
            f"/stations/{station_id.upper()}/observations", {"start": start, "end": end}
        )
        observations: list[Observation] = []
        for feature in payload.get("features", []):
            try:
                observations.append(self._observation(feature, station_id))
            except WeatherProviderError:
                # One unusable row must not discard the day. ASOS publishes
                # rows whose temperature fails QC during severe weather -- the
                # KMIA 2026-09-01T22:44Z +TSRA special was one of them -- and
                # raising here threw away the other 280 valid readings, so the
                # station held no contractual extrema for the rest of the day
                # and its markets could never seal. Drop the row, keep the day.
                continue
        return self._flag_scheduled_reports(observations)

    @staticmethod
    def _flag_scheduled_reports(observations: list[Observation]) -> list[Observation]:
        """Recover scheduled reports whose METAR text the feed left out.

        api.weather.gov sometimes publishes a real hourly METAR with its
        temperature in tenths but no ``rawMessage`` (KDAL 2026-09-12T05:53Z
        read 27.2C, the exact ``T02720211`` of the coded report every other
        feed carried), and `_observation` above can only flag a row by that
        text. The station's schedule is still visible in the rows that do
        carry it -- every ASOS files at one fixed minute (:51, :53, :56...),
        so any other row at that same minute is the scheduled report too.
        Five-minute sensor rows sit on :00/:05/.../:55, so the rule is only
        applied when the scheduled minute is not itself a multiple of five;
        otherwise a sensor row could be promoted, which is the exact
        misreading the hourly filter exists to prevent.
        """

        scheduled_minutes = {
            observation.observed_at.minute
            for observation in observations
            if observation.hourly_report and observation.observed_at.minute % 5 != 0
        }
        if not scheduled_minutes:
            return observations
        return [
            (
                observation.model_copy(update={"hourly_report": True})
                if not observation.hourly_report
                and observation.observed_at.minute in scheduled_minutes
                else observation
            )
            for observation in observations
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
        last_error: Exception | None = None
        for attempt in range(self._max_attempts):
            try:
                response = await self._client.get(path, params=params)
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                # A 404 or a malformed range will answer the same way next time;
                # only throttling and server faults are worth another attempt.
                if status != 429 and status < 500:
                    raise WeatherProviderError(
                        f"NWS request failed: {status}"
                    ) from error
                last_error = error
            except httpx.RequestError as error:
                last_error = error
            else:
                payload: Any = response.json()
                if not isinstance(payload, dict):
                    raise WeatherProviderError("NWS returned an unexpected payload")
                return payload
            if attempt + 1 < self._max_attempts:
                await asyncio.sleep(0.5 * (2**attempt))
        raise WeatherProviderError(
            f"NWS request failed after {self._max_attempts} attempts"
        ) from last_error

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
