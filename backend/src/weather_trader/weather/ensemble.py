from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from weather_trader.domain.models import StationMetadata


class EnsembleForecastError(RuntimeError):
    """Raised when the ensemble cannot support an auditable forecast."""


@dataclass(frozen=True)
class EnsembleExtremeForecast:
    station_id: str
    local_date: date
    generated_at: datetime
    member_maxima_celsius: tuple[Decimal, ...]
    member_minima_celsius: tuple[Decimal, ...]
    model_count: int
    bias_celsius: Decimal
    bias_capped: bool = False
    model_version: str = "open-meteo-icon-gefs-ecmwf-weathernext-v2"
    # Which provider built it: "open_meteo" or "nbm" (fallback, own floor).
    source: str = "open_meteo"

    @property
    def member_count(self) -> int:
        return min(len(self.member_maxima_celsius), len(self.member_minima_celsius))


@dataclass(frozen=True)
class EnsembleForecastRequest:
    station: StationMetadata
    timezone: str
    target_date: date
    now: datetime
    observed_maximum_celsius: Decimal
    observed_minimum_celsius: Decimal
    latest_temperature_celsius: Decimal


class OpenMeteoEnsembleProvider:
    """Multi-model ensemble projected onto an exact ICAO station."""

    _base_url = "https://ensemble-api.open-meteo.com"
    _default_models = (
        "icon_seamless,gfs025,ecmwf_ifs025,google_weathernext2_ensemble"
    )
    _max_request_attempts = 3

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        max_bias_celsius: Decimal = Decimal("2.5"),
        base_url: str | None = None,
        api_key: str | None = None,
        models: str | None = None,
        daily_weighted_call_budget: int = 155_000,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url or self._base_url,
            headers={
                "User-Agent": "weather-trader/0.1 contact=operations@example.invalid"
            },
            timeout=20,
        )
        self._owns_client = client is None
        self._max_bias_celsius = max_bias_celsius
        self._api_key = api_key
        self._models = models or self._default_models
        self._daily_weighted_call_budget = daily_weighted_call_budget
        self._weighted_call_date = datetime.now(UTC).date()
        self.weighted_calls_today = 0
        self.last_error: str | None = None
        # Cumulative provider telemetry.  Runtime snapshots deltas around every
        # refresh so operators can distinguish raw HTTP traffic from Open-Meteo's
        # weighted dashboard accounting without logging the API key.
        self.request_attempt_count = 0
        self.retry_count = 0
        self.successful_response_count = 0
        self.requested_model_locations = 0
        self.station_parse_failure_count = 0
        self.last_station_errors: dict[str, str] = {}

    def usage_snapshot(self) -> dict[str, object]:
        """Return the UTC-day budget state for durable checkpointing."""

        return {
            "utc_date": self._weighted_call_date.isoformat(),
            "weighted_calls": self.weighted_calls_today,
        }

    def restore_usage(self, payload: object) -> None:
        """Restore usage without carrying an old UTC day's calls forward."""

        if not isinstance(payload, dict):
            return
        try:
            usage_date = date.fromisoformat(str(payload["utc_date"]))
            weighted_calls = int(str(payload["weighted_calls"]))
        except (KeyError, TypeError, ValueError):
            return
        today = datetime.now(UTC).date()
        if usage_date != today:
            self._weighted_call_date = today
            self.weighted_calls_today = 0
            return
        self._weighted_call_date = usage_date
        self.weighted_calls_today = max(
            0, min(weighted_calls, self._daily_weighted_call_budget)
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def forecast_extremes(
        self,
        *,
        station: StationMetadata,
        timezone: str,
        target_date: date,
        now: datetime,
        observed_maximum_celsius: Decimal,
        observed_minimum_celsius: Decimal,
        latest_temperature_celsius: Decimal,
    ) -> EnsembleExtremeForecast:
        request = EnsembleForecastRequest(
            station=station,
            timezone=timezone,
            target_date=target_date,
            now=now,
            observed_maximum_celsius=observed_maximum_celsius,
            observed_minimum_celsius=observed_minimum_celsius,
            latest_temperature_celsius=latest_temperature_celsius,
        )
        forecasts = await self.forecast_extremes_batch((request,))
        try:
            return forecasts[f"{station.station_id.upper()}|{target_date.isoformat()}"]
        except KeyError as error:
            raise EnsembleForecastError("ensemble_station_missing") from error

    async def forecast_extremes_batch(
        self, requests: Sequence[EnsembleForecastRequest]
    ) -> dict[str, EnsembleExtremeForecast]:
        """Fetch several station forecasts in one API request.

        Open-Meteo accepts comma-separated coordinates and timezones. Batching
        avoids the burst of one request per station that triggered public-endpoint
        429 responses while preserving one independently bias-corrected result per
        station.
        """
        if not requests:
            return {}
        if any(
            item.station.latitude is None or item.station.longitude is None
            for item in requests
        ):
            raise EnsembleForecastError("station_coordinates_unavailable")
        # One coordinate per station (2026-11-23): a two-day response already
        # carries today AND tomorrow, so requesting the station once per target
        # day doubled the weighted calls and exhausted the free daily quota by
        # mid-day. Each request is still parsed independently against the
        # shared payload, so today/tomorrow projections are unchanged.
        locations: list[EnsembleForecastRequest] = []
        location_index: dict[tuple[str, ...], int] = {}
        request_locations: list[int] = []
        for item in requests:
            key = self._location_key(item)
            if key not in location_index:
                location_index[key] = len(locations)
                locations.append(item)
            request_locations.append(location_index[key])
        params = {
            "latitude": ",".join(str(item.station.latitude) for item in locations),
            "longitude": ",".join(str(item.station.longitude) for item in locations),
            "hourly": "temperature_2m",
            "models": self._models,
            # Two days: the distribution lane prices tomorrow's bins the
            # evening before (2026-09-15); today's projection is unchanged.
            "forecast_days": "2",
            "timezone": ",".join(item.timezone for item in locations),
            # Temperature markets resolve over land. This prevents coastal
            # stations from being projected onto a nearby sea grid cell.
            "cell_selection": "land",
        }
        elevations = [item.station.elevation_meters for item in locations]
        if all(value is not None for value in elevations):
            params["elevation"] = ",".join(str(value) for value in elevations)
        payload = await self._request_payload(params)
        payloads = payload if isinstance(payload, list) else [payload]
        if len(payloads) != len(locations) or not all(
            isinstance(item, dict) for item in payloads
        ):
            raise EnsembleForecastError("ensemble_batch_payload_invalid")
        results: dict[str, EnsembleExtremeForecast] = {}
        for request, location in zip(requests, request_locations, strict=True):
            item = payloads[location]
            station_id = request.station.station_id.upper()
            # Keyed by station AND day: the same station is requested for
            # today and tomorrow in one refresh (2026-09-15), and keying by
            # station alone let tomorrow's forecast overwrite today's -- the
            # forecast lane then saw `ensemble_forecast_unavailable` on every
            # live market.
            result_key = f"{station_id}|{request.target_date.isoformat()}"
            try:
                results[result_key] = self._parse(
                    item,
                    station_id=request.station.station_id,
                    timezone=request.timezone,
                    target_date=request.target_date,
                    now=request.now,
                    observed_maximum_celsius=request.observed_maximum_celsius,
                    observed_minimum_celsius=request.observed_minimum_celsius,
                    latest_temperature_celsius=request.latest_temperature_celsius,
                )
            except EnsembleForecastError as error:
                # A bias or payload issue at one coordinate must not cause the
                # other locations in the same paid request to be downloaded
                # again. Keep the valid forecasts and audit the isolated miss.
                self.station_parse_failure_count += 1
                self.last_station_errors[station_id] = str(error)
        return results

    @staticmethod
    def _location_key(item: EnsembleForecastRequest) -> tuple[str, ...]:
        """Requests sharing this key are served by one coordinate in a call."""

        return (
            item.station.station_id.upper(),
            str(item.station.latitude),
            str(item.station.longitude),
            str(item.station.elevation_meters),
            item.timezone,
        )

    def estimated_weighted_calls(
        self, requests: Sequence[EnsembleForecastRequest]
    ) -> int:
        """Weighted calls a refresh of ``requests`` will charge to the budget."""

        locations = {self._location_key(item) for item in requests}
        models = max(1, len(self._models.split(",")))
        return len(locations) * models

    def remaining_weighted_calls(self, now: datetime) -> int:
        """Budget left for the current UTC day (a new day starts at zero)."""

        if now.astimezone(UTC).date() != self._weighted_call_date:
            return self._daily_weighted_call_budget
        return max(0, self._daily_weighted_call_budget - self.weighted_calls_today)

    async def past_member_extremes(
        self,
        *,
        station: StationMetadata,
        timezone: str,
        past_days: int = 7,
    ) -> dict[date, tuple[list[Decimal], list[Decimal]]]:
        """Raw member daily maxima/minima for the last ``past_days`` local
        days (no bias), keyed by local date. Feeds the per-station bias the
        distribution lane applies to tomorrow's projection: compared with the
        observed extremes of the same days it says how much hotter/colder the
        station runs than the grid (KMIA reads ~2C above the models, Milan
        Linate too), which is exactly what the market already prices in."""

        if station.latitude is None or station.longitude is None:
            raise EnsembleForecastError("station_coordinates_unavailable")
        params = {
            "latitude": str(station.latitude),
            "longitude": str(station.longitude),
            "hourly": "temperature_2m",
            "models": self._models,
            "forecast_days": "1",
            "past_days": str(past_days),
            "timezone": timezone,
            "cell_selection": "land",
        }
        if station.elevation_meters is not None:
            params["elevation"] = str(station.elevation_meters)
        payload = await self._request_payload(params)
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        hourly = payload.get("hourly") if isinstance(payload, dict) else None
        if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
            raise EnsembleForecastError("ensemble_hourly_missing")
        times = [datetime.fromisoformat(str(value)) for value in hourly["time"]]
        member_keys = sorted(
            key for key, values in hourly.items()
            if key.startswith("temperature_2m_member") and isinstance(values, list)
        )
        by_day: dict[date, list[int]] = {}
        for index, value in enumerate(times):
            by_day.setdefault(value.date(), []).append(index)
        out: dict[date, tuple[list[Decimal], list[Decimal]]] = {}
        for day, indices in by_day.items():
            if len(indices) < 20:
                continue  # partial day (today) -- not a full day of members
            maxima: list[Decimal] = []
            minima: list[Decimal] = []
            for key in member_keys:
                values = hourly[key]
                vals = [Decimal(str(values[i])) for i in indices if i < len(values) and values[i] is not None]
                if vals:
                    maxima.append(max(vals))
                    minima.append(min(vals))
            if maxima:
                out[day] = (maxima, minima)
        return out

    async def forecast_extremes_resilient(
        self,
        requests: Sequence[EnsembleForecastRequest],
        *,
        batch_size: int = 5,
        max_concurrency: int = 2,
    ) -> dict[str, EnsembleExtremeForecast]:
        """Recover valid stations when one station invalidates a forecast batch.

        Provider-wide HTTP failures retain the normal bounded retry behavior and
        are not multiplied. Station-specific payload, bias or coordinate errors
        split only the affected batch until the failing station is isolated.
        """

        if batch_size < 1 or max_concurrency < 1:
            raise ValueError("batch_size and max_concurrency must be positive")
        self.last_station_errors = {}
        # Batch by coordinate, not by request: a station's today and tomorrow
        # requests must share a batch so they share one paid coordinate.
        groups: dict[tuple[str, ...], list[EnsembleForecastRequest]] = {}
        for item in requests:
            groups.setdefault(self._location_key(item), []).append(item)
        ordered_groups = list(groups.values())
        batches = [
            [item for group in ordered_groups[offset : offset + batch_size] for item in group]
            for offset in range(0, len(ordered_groups), batch_size)
        ]
        semaphore = asyncio.Semaphore(max_concurrency)

        async def request_batch(
            batch: list[EnsembleForecastRequest],
        ) -> dict[str, EnsembleExtremeForecast]:
            async with semaphore:
                return await self.forecast_extremes_batch(batch)

        async def recover_batch(
            batch: list[EnsembleForecastRequest],
        ) -> dict[str, EnsembleExtremeForecast]:
            try:
                return await request_batch(batch)
            except EnsembleForecastError as error:
                provider_failure = str(error).startswith(
                    (
                        "ensemble_http_",
                        "ensemble_request_",
                        "ensemble_response_",
                        "ensemble_daily_",
                    )
                )
                batch_groups: dict[tuple[str, ...], list[EnsembleForecastRequest]] = {}
                for item in batch:
                    batch_groups.setdefault(self._location_key(item), []).append(item)
                split_groups = list(batch_groups.values())
                if provider_failure or len(split_groups) == 1:
                    return {}
                midpoint = len(split_groups) // 2
                recovered = await asyncio.gather(
                    recover_batch([i for g in split_groups[:midpoint] for i in g]),
                    recover_batch([i for g in split_groups[midpoint:] for i in g]),
                )
                return {
                    station_id: forecast
                    for result in recovered
                    for station_id, forecast in result.items()
                }

        recovered_batches = await asyncio.gather(
            *(recover_batch(batch) for batch in batches)
        )
        return {
            station_id: forecast
            for result in recovered_batches
            for station_id, forecast in result.items()
        }

    async def _request_payload(self, params: dict[str, str]) -> Any:
        request_params = dict(params)
        if self._api_key:
            request_params["apikey"] = self._api_key
        locations = max(1, len(str(params.get("latitude", "")).split(",")))
        models = max(1, len(str(params.get("models", "")).split(",")))
        response: httpx.Response | None = None
        for attempt in range(self._max_request_attempts):
            today = datetime.now(UTC).date()
            if today != self._weighted_call_date:
                self._weighted_call_date = today
                self.weighted_calls_today = 0
            weighted_calls = locations * models
            if (
                self.weighted_calls_today + weighted_calls
                > self._daily_weighted_call_budget
            ):
                self.last_error = "ensemble_daily_budget_exhausted"
                raise EnsembleForecastError(self.last_error)
            self.weighted_calls_today += weighted_calls
            self.request_attempt_count += 1
            self.requested_model_locations += weighted_calls
            try:
                response = await self._client.get("/v1/ensemble", params=request_params)
            except httpx.RequestError as error:
                if attempt + 1 == self._max_request_attempts:
                    self.last_error = "ensemble_request_failed"
                    raise EnsembleForecastError("ensemble_request_failed") from error
                self.retry_count += 1
                await asyncio.sleep(2**attempt)
                continue
            if response.status_code not in {429, 500, 502, 503, 504}:
                break
            if attempt + 1 == self._max_request_attempts:
                self.last_error = f"ensemble_http_{response.status_code}"
                raise EnsembleForecastError(self.last_error)
            self.retry_count += 1
            retry_after = response.headers.get("retry-after")
            try:
                delay = min(10.0, max(1.0, float(retry_after or 0)))
            except ValueError:
                delay = float(2**attempt)
            await asyncio.sleep(delay)
        if response is None:
            self.last_error = "ensemble_response_missing"
            raise EnsembleForecastError("ensemble_response_missing")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            self.last_error = f"ensemble_http_{error.response.status_code}"
            raise EnsembleForecastError(self.last_error) from error
        try:
            payload = response.json()
        except ValueError as error:
            self.last_error = "ensemble_response_invalid"
            raise EnsembleForecastError(self.last_error) from error
        self.successful_response_count += 1
        self.last_error = None
        return payload

    def _parse(
        self,
        payload: dict[str, Any],
        *,
        station_id: str,
        timezone: str,
        target_date: date,
        now: datetime,
        observed_maximum_celsius: Decimal,
        observed_minimum_celsius: Decimal,
        latest_temperature_celsius: Decimal,
    ) -> EnsembleExtremeForecast:
        hourly = payload.get("hourly")
        if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
            raise EnsembleForecastError("ensemble_hourly_missing")
        times = [datetime.fromisoformat(str(value)) for value in hourly["time"]]
        local_now = now.astimezone(ZoneInfo(timezone)).replace(tzinfo=None)
        current_hour = local_now.replace(minute=0, second=0, microsecond=0)
        # A future day is projected whole; only the running day merges the
        # extremes already observed and drops the hours already gone.
        merge_observed = target_date <= local_now.date()
        relevant_indices = [
            index
            for index, value in enumerate(times)
            if value.date() == target_date and (value >= current_hour or not merge_observed)
        ]
        if not relevant_indices:
            raise EnsembleForecastError("ensemble_no_remaining_hours")

        member_keys = sorted(
            key
            for key, values in hourly.items()
            if key.startswith("temperature_2m_member") and isinstance(values, list)
        )
        if not member_keys:
            raise EnsembleForecastError("ensemble_members_missing")
        model_count = len({self._model_family(key) for key in member_keys})

        # Bias is always measured at the current hour against the live reading.
        now_indices = [index for index, value in enumerate(times) if value == current_hour]
        current_index = now_indices[0] if now_indices else relevant_indices[0]
        current_values = [
            Decimal(str(hourly[key][current_index]))
            for key in member_keys
            if current_index < len(hourly[key])
            and hourly[key][current_index] is not None
        ]
        if not current_values:
            raise EnsembleForecastError("ensemble_current_values_missing")
        raw_bias = latest_temperature_celsius - Decimal(str(median(current_values)))
        bias_capped = abs(raw_bias) > self._max_bias_celsius
        bias = max(
            -self._max_bias_celsius,
            min(self._max_bias_celsius, raw_bias),
        )
        if not merge_observed:
            # A future day gets the raw ensemble. Today's bias is a statement
            # about today's air mass; carrying it across a front is how the
            # first distribution pass (2026-09-15) read Paris' next-day
            # minimum as 16C at 51% while every model said 13C -- and bought
            # the bin at 0.027 against a market that was right.
            bias = Decimal(0)

        maxima: list[Decimal] = []
        minima: list[Decimal] = []
        for key in member_keys:
            values = hourly[key]
            projected = [
                Decimal(str(values[index])) + bias
                for index in relevant_indices
                if index < len(values) and values[index] is not None
            ]
            if not projected:
                continue
            if merge_observed:
                maxima.append(max(observed_maximum_celsius, max(projected)))
                minima.append(min(observed_minimum_celsius, min(projected)))
            else:
                maxima.append(max(projected))
                minima.append(min(projected))
        if not maxima or len(maxima) != len(minima):
            raise EnsembleForecastError("ensemble_extremes_missing")
        return EnsembleExtremeForecast(
            station_id=station_id.upper(),
            local_date=target_date,
            generated_at=datetime.now(UTC),
            member_maxima_celsius=tuple(maxima),
            member_minima_celsius=tuple(minima),
            model_count=model_count,
            bias_celsius=bias,
            bias_capped=bias_capped,
        )

    @staticmethod
    def _model_family(key: str) -> str:
        if "icon_" in key:
            return "icon"
        if "ncep_gefs" in key:
            return "gefs"
        if "ecmwf_ifs" in key:
            return "ecmwf"
        if "google_weathernext" in key:
            return "weathernext"
        return key.rsplit("_", 1)[-1]
