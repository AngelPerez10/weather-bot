"""Ensemble/NBM forecasts and the recent-history veto data."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from zoneinfo import ZoneInfo

from weather_trader.domain.models import ResolutionSpec
from weather_trader.paper import StationExtrema
from weather_trader.runtime_parts.observations import ObservationsLayer
from weather_trader.weather import (
    EnsembleExtremeForecast,
    EnsembleForecastError,
    EnsembleForecastRequest,
)

logger = logging.getLogger("weather_trader.runtime")


class ForecastsLayer(ObservationsLayer):
    """Ensemble/NBM forecasts and the recent-history veto data."""

    async def _refresh_recent_history(self, now: datetime) -> None:
        """Rebuild each active station's last N completed local days of
        daily extremes from the METAR archive (one batched fetch)."""

        days = self._settings.paper_probabilistic_recent_history_days
        if days <= 0:
            return
        station_ids = self._active_observation_station_ids(now)
        if not station_ids:
            return
        timezones: dict[str, str] = {}
        for spec in self._read_model.specs.values():
            station_id = (spec.station_id or "").upper()
            if station_id and spec.timezone and station_id not in timezones:
                timezones[station_id] = spec.timezone
        observations = await self._weather.observations_for_stations(
            station_ids, hours=(days + 1) * 24
        )
        grouped: dict[str, dict[date, list[Decimal]]] = {}
        for observation in observations:
            station_id = observation.station_id.upper()
            timezone_info = ZoneInfo(timezones.get(station_id, "UTC"))
            local_date = observation.observed_at.astimezone(timezone_info).date()
            grouped.setdefault(station_id, {}).setdefault(local_date, []).append(
                observation.temperature_celsius
            )
        cache: dict[str, tuple[tuple[date, Decimal, Decimal], ...]] = {}
        for station_id, by_day in grouped.items():
            today = now.astimezone(ZoneInfo(timezones.get(station_id, "UTC"))).date()
            cache[station_id] = tuple(
                (local_date, max(values), min(values))
                for local_date, values in sorted(by_day.items(), reverse=True)
                # A day is only evidence once it is over; today's running
                # extreme is the live extrema's job.
                if local_date < today
            )[:days]
        self._recent_extremes_cache = cache
        self._recent_history_refreshed_at = now
        self._recent_history_refresh_error = None

    async def _run_recent_history(self) -> None:
        while True:
            try:
                await self._refresh_recent_history(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the advisory feed alive
                self._recent_history_refresh_error = type(exc).__name__
                logger.warning("Recent-history refresh unavailable: %s", type(exc).__name__)
            # The task starts before discovery has produced any spec, so the
            # first pass usually sees no active station; retry on a short
            # clock until the cache is populated, then settle to the hourly one.
            await asyncio.sleep(
                float(self._settings.recent_history_refresh_seconds)
                if self._recent_extremes_cache
                else 30.0
            )

    def _candidate_forecast(
        self, station_key: tuple[str, date]
    ) -> EnsembleExtremeForecast | None:
        """Open-Meteo while it is fresh; otherwise the NBM fallback.

        Open-Meteo entries survive a failed refresh (quota, outage) for the
        rest of the local day, so "present" is not "usable": an old one used
        to hide a fresh NBM forecast exactly when the fallback was needed.
        """

        open_meteo = self._forecast_cache.get(station_key)
        if open_meteo is not None and self._forecast_is_fresh(open_meteo):
            return open_meteo
        return self._nbm_forecast_cache.get(station_key) or open_meteo

    def _forecast_is_fresh(
        self, forecast: EnsembleExtremeForecast, now: datetime | None = None
    ) -> bool:
        age = ((now or datetime.now(UTC)) - forecast.generated_at).total_seconds()
        return age <= self._settings.paper_forecast_max_age_seconds

    def _nbm_fallback_in_use(self, key: tuple[str, date], now: datetime) -> bool:
        open_meteo = self._forecast_cache.get(key)
        return open_meteo is None or not self._forecast_is_fresh(open_meteo, now)

    async def _run_nbm_forecast(self) -> None:
        """Keep NBM fallback forecasts current apart from the trading cycle."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_nbm(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the fallback task alive
                self._paper_nbm_refresh_error = type(exc).__name__
                logger.warning("NBM forecast loop error: %s", type(exc).__name__)
            await asyncio.sleep(float(self._settings.nbm_rebuild_seconds))

    async def _refresh_nbm(self, now: datetime) -> None:
        """Download a newer NBM cycle when due, then rebuild today's forecasts.

        Rebuilding is pure computation over the held cycle, so it runs every
        loop against the live observed extremes; the download only happens
        when a newer hourly cycle has been published.
        """

        assert self._nbm is not None
        if (
            self._nbm_checked_at is None
            or (now - self._nbm_checked_at).total_seconds()
            >= self._settings.nbm_refresh_seconds
        ):
            self._nbm_checked_at = now
            await self._nbm.refresh(now)
        rebuilt: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        errors: dict[str, str] = {}
        filters = self._contract_row_filters()
        for (station_id, target_date), timezone in self._active_forecast_stations(
            now
        ).items():
            if now.astimezone(ZoneInfo(timezone)).date() != target_date:
                continue
            extrema = self._extrema(
                station_id,
                timezone,
                target_date,
                **filters.get((station_id, target_date), {}),
            )
            if extrema is None or extrema.latest_temperature_celsius is None:
                continue
            guidance = self._nbm.guidance(station_id)
            if guidance is None:
                continue
            try:
                rebuilt[(station_id, target_date)] = self._nbm.forecast(
                    station_id=station_id,
                    timezone=timezone,
                    target_date=target_date,
                    now=now,
                    observed_maximum_celsius=extrema.maximum_celsius,
                    observed_minimum_celsius=extrema.minimum_celsius,
                    latest_temperature_celsius=extrema.latest_temperature_celsius,
                    guidance=guidance,
                )
            except EnsembleForecastError as error:
                errors[station_id] = str(error)
        changed = {
            key
            for key, forecast in rebuilt.items()
            if self._nbm_fallback_in_use(key, now)
            and self._nbm_forecast_cache.get(key) != forecast
        }
        self._nbm_forecast_cache = rebuilt
        if changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(
                station_id for station_id, _ in changed
            )
        self._paper_nbm_last_rebuild_at = now
        self._paper_nbm_refresh_error = (
            next(iter(errors.values())) if errors and not rebuilt else None
        )

    async def _refresh_forecasts(
        self, now: datetime, *, station_ids: set[str] | None = None
    ) -> None:
        """Refresh ensemble forecasts.

        ``station_ids`` limits the download to stations whose market day just
        became requestable (2026-11-23): re-downloading every station each time
        a new local day started roughly doubled the daily weighted calls. A
        partial refresh never resets the scheduled full-refresh clock and never
        drops other stations' cached forecasts.
        """

        refresh_started = perf_counter()
        all_stations = self._active_forecast_stations(now)
        stations = (
            all_stations
            if station_ids is None
            else {
                key: timezone
                for key, timezone in all_stations.items()
                if key[0] in station_ids
            }
        )
        filters = self._contract_row_filters()

        def contract_extrema(
            station_id: str, timezone: str, target_date: date
        ) -> StationExtrema | None:
            day = min(target_date, now.astimezone(ZoneInfo(timezone)).date())
            return self._extrema(
                station_id, timezone, day, **filters.get((station_id, day), {})
            )

        requestable = {
            station_date
            for station_date, timezone in stations.items()
            if (
                extrema := contract_extrema(station_date[0], timezone, station_date[1])
            )
            is not None
            and extrema.latest_temperature_celsius is not None
        }
        # Only running-day keys: a key fetched as "tomorrow" must still count
        # as new when its local day starts, or it keeps yesterday's projection.
        self._forecast_attempted_station_ids.update(
            key
            for key in requestable
            if key[1] == now.astimezone(ZoneInfo(stations[key])).date()
        )
        missing_metadata = sorted(
            {station_id for station_id, _ in requestable} - self._station_metadata_cache.keys()
        )
        if missing_metadata:
            try:
                self._station_metadata_cache.update(
                    await self._weather.station_metadata_for_stations(missing_metadata)
                )
            except Exception as exc:  # noqa: BLE001 - use cached metadata across provider outages
                logger.warning(
                    "Station metadata batch unavailable for %d stations: %s",
                    len(missing_metadata),
                    type(exc).__name__,
                )

        requests: list[EnsembleForecastRequest] = []
        for (station_id, target_date), timezone in sorted(stations.items()):
            # A tomorrow request still needs today's live reading for the
            # bias term; the provider ignores the observed extremes for it.
            extrema = contract_extrema(station_id, timezone, target_date)
            if extrema is None or extrema.latest_temperature_celsius is None:
                continue
            metadata = self._station_metadata_cache.get(station_id)
            if metadata is None:
                logger.warning(
                    "Station metadata unavailable for %s after batch refresh",
                    station_id,
                )
                continue
            requests.append(
                EnsembleForecastRequest(
                    station=metadata,
                    timezone=timezone,
                    target_date=target_date,
                    now=now,
                    observed_maximum_celsius=extrema.maximum_celsius,
                    observed_minimum_celsius=extrema.minimum_celsius,
                    latest_temperature_celsius=extrema.latest_temperature_celsius,
                )
            )

        if station_ids is None:
            estimate = getattr(self._forecast, "estimated_weighted_calls", None)
            if callable(estimate):
                self._forecast_full_refresh_cost = int(estimate(requests))
        # Five-location batches keep response sizes bounded. The provider parses
        # every coordinate independently, so one bad station no longer triggers
        # paid re-downloads of the valid locations in its batch.
        forecasts = await self._forecast.forecast_extremes_resilient(
            requests,
            batch_size=self._settings.paper_forecast_batch_size,
            max_concurrency=self._settings.paper_forecast_max_concurrency,
        )
        refreshed_forecasts = {
            (forecast.station_id.upper(), forecast.local_date): forecast
            for forecast in forecasts.values()
        }
        forecast_changed = any(
            self._forecast_cache.get(key) != forecast
            for key, forecast in refreshed_forecasts.items()
        )
        self._forecast_cache.update(refreshed_forecasts)
        successes = len(forecasts)
        active_keys = set(all_stations)
        self._forecast_cache = {
            station_date: forecast
            for station_date, forecast in self._forecast_cache.items()
            if station_date in active_keys
        }
        if station_ids is None:
            self._forecast_refreshed_at = now
        if forecast_changed:
            self._paper_entry_inputs_revision += 1
            if self._settings.paper_allow_ensemble_confirmation:
                self._paper_pending_entry_station_ids.update(
                    station_id for station_id, _ in refreshed_forecasts
                )
        if station_ids is None or (requests and not forecasts):
            self._paper_forecast_refresh_error = (
                self._forecast.last_error if requests and not forecasts else None
            )
        self._paper_forecast_refresh_ms = (perf_counter() - refresh_started) * 1000
        logger.info(
            "Ensemble %s refresh prepared %d/%d stations",
            "full" if station_ids is None else "incremental",
            successes,
            len(stations),
        )

    def _forecast_refresh_interval_seconds(self, now: datetime) -> float:
        """Scheduled full-refresh interval, stretched to last the UTC day.

        The configured interval is a floor. When the remaining weighted budget
        cannot pay one full refresh per interval until the provider's UTC
        reset, the interval grows so the budget is spread over the rest of the
        day instead of running out by mid-day (2026-11-23). A tenth of the
        remaining budget is held back for incremental refreshes of stations
        whose market day starts later.
        """

        base = float(self._settings.paper_forecast_refresh_seconds)
        cost = self._forecast_full_refresh_cost
        remaining_of = getattr(self._forecast, "remaining_weighted_calls", None)
        if cost <= 0 or not callable(remaining_of):
            return base
        utc_now = now.astimezone(UTC)
        next_reset = datetime.combine(
            utc_now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
        )
        last = self._forecast_refreshed_at or utc_now
        span = max(1.0, (next_reset - last).total_seconds())
        affordable_refreshes = int(remaining_of(now)) * 0.9 / cost
        if affordable_refreshes < 1:
            # Not even one full refresh left: wait for the provider reset.
            return span
        return max(base, span / affordable_refreshes)

    def _requestable_forecast_station_ids(self, now: datetime) -> set[tuple[str, date]]:
        filters = self._contract_row_filters()
        return {
            (spec.station_id.upper(), spec.local_date)
            for spec in self._read_model.specs.values()
            if self._is_market_local_today(spec, now)
            and spec.local_date
            and spec.station_id
            and spec.timezone
            and len(spec.station_id) == 4
            and spec.station_id.isalpha()
            and spec.station_id not in {"NOAA", "METAR"}
            and (
                extrema := self._extrema(
                    spec.station_id,
                    spec.timezone,
                    spec.local_date,
                    **filters.get(
                        (spec.station_id.upper(), spec.local_date), {}
                    ),
                )
            )
            is not None
            and extrema.latest_temperature_celsius is not None
        }

    def _active_forecast_stations(self, now: datetime) -> dict[tuple[str, date], str]:
        # Tomorrow's dates are included for the distribution lane, which
        # prices tomorrow's bins the evening before.
        return {
            (spec.station_id.upper(), spec.local_date): spec.timezone
            for spec in self._read_model.specs.values()
            if (self._is_market_local_today(spec, now) or self._is_market_local_tomorrow(spec, now))
            and spec.local_date
            and spec.station_id
            and spec.timezone
            and len(spec.station_id) == 4
            and spec.station_id.isalpha()
            and spec.station_id not in {"NOAA", "METAR"}
        }

    @staticmethod
    def _is_market_local_tomorrow(spec: ResolutionSpec, now: datetime) -> bool:
        if spec.local_date is None or not spec.timezone:
            return False
        try:
            local_date = now.astimezone(ZoneInfo(spec.timezone)).date()
        except (KeyError, ValueError):
            return False
        return spec.local_date == local_date + timedelta(days=1)
