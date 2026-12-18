"""Refresh loops of each contractual and corroborating feed."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from time import perf_counter

from weather_trader.domain.models import ResolutionSpec
from weather_trader.paper import StationExtrema
from weather_trader.runtime_parts.observations import ObservationsLayer
from weather_trader.weather import PrimaryDailyExtrema, WeatherProviderError
from weather_trader.weather.hko import HKO_STATION_ID

logger = logging.getLogger("weather_trader.runtime")


class WeatherSourcesLayer(ObservationsLayer):
    """Refresh loops of each contractual and corroborating feed."""

    async def _run_twc_weather(self) -> None:
        """Poll TWC independently so comparison traffic cannot block trading."""

        while True:
            interval = float(self._settings.twc_refresh_seconds)
            try:
                now = datetime.now(UTC)
                station_ids = self._active_observation_station_ids(now)
                self._paper_twc_weather_station_count = len(station_ids)
                priority_station_ids = self._priority_observation_station_ids(
                    now, limit=self._settings.twc_priority_station_count
                )
                if priority_station_ids and self._twc_weather is not None:
                    # CoD accepts one ICAO per request. Spread complete sweeps
                    # over the day so the 50k/day trial cap cannot be exceeded.
                    # Only the most actionable stations use this fast lane;
                    # NOAA continues to cover the complete market universe.
                    budget_interval = (
                        86_400
                        * len(priority_station_ids)
                        / self._settings.twc_daily_request_budget
                    )
                    interval = max(interval, budget_interval)
                    self._paper_twc_weather_effective_interval_seconds = interval
                    await self._refresh_twc_weather(now, priority_station_ids)
            except Exception as exc:  # noqa: BLE001 - keep comparison task alive
                self._paper_twc_weather_refresh_error = type(exc).__name__
                logger.warning(
                    "TWC comparison refresh unavailable; execution feeds remain active: %s",
                    type(exc).__name__,
                )
            await asyncio.sleep(interval)

    async def _run_synoptic_weather(self) -> None:
        """Poll Synoptic as a second, independent US-station feed.

        One request covers every station -- unlike TWC's per-ICAO calls --
        so there is no per-request budget to spread over the day.
        """

        while True:
            try:
                await self._refresh_synoptic_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep comparison task alive
                self._paper_synoptic_refresh_error = type(exc).__name__
                logger.warning(
                    "Synoptic corroboration refresh unavailable; execution feeds remain active: %s",
                    type(exc).__name__,
                )
            await asyncio.sleep(self._settings.synoptic_refresh_seconds)

    async def _refresh_synoptic_weather(self, now: datetime) -> None:
        if self._synoptic_weather is None:
            return
        # The free tier only serves US stations. Asking for the international
        # ones every poll returned nothing for them and inflated the provider's
        # failure counter on every cycle (37 of 48 "failing" was just non-US
        # coverage, not an outage). Restrict the request to the stations it can
        # actually answer so the health metric stays meaningful.
        station_ids = [
            station_id
            for station_id in self._active_observation_station_ids(now)
            if station_id.startswith("K")
        ]
        self._paper_synoptic_station_count = len(station_ids)
        if not station_ids:
            return
        observations = await self._synoptic_weather.latest_observations_for_stations(
            station_ids
        )
        self._ingest_weather_observations(observations, now)
        self._paper_synoptic_covered_station_count = len(observations)
        self._paper_synoptic_refresh_error = None

    async def _run_checkwx_corroboration(self) -> None:
        """Poll CheckWX as a second, independent *global* station feed.

        Synoptic's free tier only covers US stations, so it gives US markets
        real two-source corroboration while international ones stay on a
        single source. CheckWX is a genuine worldwide METAR aggregator, so
        this closes that gap -- it never competes with tgftp for the fast
        lane, it only ever confirms or disputes what the fast lane and
        primary source already said. Billed per request, so calls are spread
        across the day against the same budget as the fast-lane fallback use.
        """

        interval = float(self._settings.checkwx_corroboration_refresh_seconds)
        while True:
            try:
                if self._checkwx_corroboration is not None:
                    now = datetime.now(UTC)
                    station_ids = self._active_observation_station_ids(now)
                    self._paper_checkwx_corroboration_station_count = len(station_ids)
                    priority_cfg = (
                        self._settings.checkwx_corroboration_priority_refresh_seconds
                    )
                    # Between full sweeps the loop ticks at the priority cadence;
                    # with no priority lane it ticks at the full-sweep cadence.
                    base_interval = (
                        float(priority_cfg)
                        if priority_cfg > 0
                        else float(self._settings.checkwx_corroboration_refresh_seconds)
                    )
                    station_count = min(
                        len(station_ids), self._checkwx_corroboration.station_limit
                    )
                    budget = self._checkwx_corroboration.daily_request_budget
                    budget_interval = (
                        86_400
                        * self._checkwx_corroboration.requests_per_refresh(station_count)
                        / budget
                        if budget
                        else 0.0
                    )
                    interval = max(base_interval, budget_interval)
                    self._paper_checkwx_corroboration_effective_interval_seconds = interval
                    if station_ids:
                        full_due = (
                            priority_cfg <= 0
                            or self._checkwx_corroboration_full_refreshed_at is None
                            or (
                                now - self._checkwx_corroboration_full_refreshed_at
                            ).total_seconds()
                            >= self._settings.checkwx_corroboration_refresh_seconds
                        )
                        if full_due:
                            targets = station_ids
                        else:
                            targets = self._priority_observation_station_ids(now)
                            self._paper_checkwx_corroboration_priority_station_count = len(
                                targets
                            )
                        if targets:
                            observations = (
                                await self._checkwx_corroboration.latest_observations_for_stations(
                                    targets
                                )
                            )
                            self._ingest_weather_observations(observations, now)
                            self._paper_checkwx_corroboration_refresh_error = None
                            self._checkwx_corroboration_refreshed_at = now
                            if full_due:
                                self._paper_checkwx_corroboration_covered_station_count = (
                                    len(observations)
                                )
                                self._checkwx_corroboration_full_refreshed_at = now
            except Exception as exc:  # noqa: BLE001 - keep comparison task alive
                self._paper_checkwx_corroboration_refresh_error = type(exc).__name__
                logger.warning(
                    "CheckWX corroboration refresh unavailable; execution feeds remain active: %s",
                    type(exc).__name__,
                )
            await asyncio.sleep(interval)

    def _nws_contractual_specs(
        self, now: datetime
    ) -> list[tuple[str, date, bool]]:
        """Stations whose own market rules name the weather.gov timeseries page.

        api.weather.gov only serves US stations, so international timeseries
        markets go to the Synoptic-backed feed instead. The third element
        carries the market's own "Show Hourly Data" clause: api.weather.gov
        streams the full five-minute ASOS record, and only the scheduled
        reports may settle a market that names the hourly view.
        """

        keys: list[tuple[str, date, bool]] = []
        seen: set[tuple[str, date]] = set()
        for spec in self._read_model.specs.values():
            source = (spec.resolution_source or "").casefold()
            if "weather.gov/wrh/timeseries" not in source:
                continue
            station_id = (spec.station_id or "").upper()
            if not station_id.startswith("K") or spec.local_date is None:
                continue
            if not self._is_market_local_today(spec, now):
                continue
            key = (station_id, spec.local_date)
            if key in seen:
                continue
            seen.add(key)
            keys.append((station_id, spec.local_date, spec.hourly_data_only))
        return keys[: self._settings.nws_max_stations]

    async def _refresh_nws_weather(self, now: datetime) -> None:
        """Refresh the contractual NWS extrema for weather.gov markets."""

        if self._nws_weather is None:
            return
        keys = self._nws_contractual_specs(now)
        self._paper_nws_station_count = len({station for station, _, _ in keys})
        if not keys:
            return
        results = await asyncio.gather(
            *(
                self._nws_weather.observations_for_day(station_id, local_date)
                for station_id, local_date, _ in keys
            ),
            return_exceptions=True,
        )
        failures: list[str] = []
        for (station_id, local_date, hourly_only), result in zip(
            keys, results, strict=True
        ):
            if isinstance(result, BaseException):
                failures.append(f"{station_id}:{type(result).__name__}")
                continue
            spec_timezone = next(
                (
                    spec.timezone
                    for spec in self._read_model.specs.values()
                    if (spec.station_id or "").upper() == station_id
                    and spec.local_date == local_date
                    and spec.timezone
                ),
                None,
            )
            extrema = self._extrema_from_observations(
                result,
                station_id,
                spec_timezone or "UTC",
                local_date,
                hourly_only=hourly_only,
            )
            if extrema is not None:
                self._nws_extrema_cache[(station_id, local_date)] = extrema
            elif hourly_only:
                # Fail closed: the market settles on the hourly view and this
                # station has published no scheduled report for the day yet.
                self._nws_extrema_cache.pop((station_id, local_date), None)
                failures.append(f"{station_id}:no_hourly_rows")
        active = {(station_id, local_date) for station_id, local_date, _ in keys}
        self._nws_extrema_cache = {
            key: value for key, value in self._nws_extrema_cache.items() if key in active
        }
        self._paper_nws_refresh_error = ",".join(sorted(failures)[:10]) or None
        self._paper_nws_last_refresh_at = now

    async def _run_nws_weather(self) -> None:
        """Poll the contractual NWS feed apart from the trading cycle."""

        while True:
            try:
                await self._refresh_nws_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the feed task alive
                self._paper_nws_refresh_error = type(exc).__name__
                logger.warning(
                    "NWS contractual refresh unavailable; METAR remains active: %s",
                    exc,
                )
            await asyncio.sleep(float(self._settings.nws_refresh_seconds))

    def _intl_timeseries_specs(
        self, now: datetime
    ) -> list[tuple[str, date, str, bool]]:
        """Non-US stations whose rules name the weather.gov timeseries page.

        The US ("K") stations stay on api.weather.gov via _nws_contractual_specs;
        everything else here goes to the Synoptic-backed feed that the same page
        actually reads from.
        """

        keys: list[tuple[str, date, str, bool]] = []
        seen: set[tuple[str, date]] = set()
        for spec in self._read_model.specs.values():
            source = (spec.resolution_source or "").casefold()
            if "weather.gov/wrh/timeseries" not in source:
                continue
            station_id = (spec.station_id or "").upper()
            if (
                len(station_id) != 4
                or not station_id.isalpha()
                or station_id.startswith("K")
                or spec.local_date is None
                or not spec.timezone
            ):
                continue
            if not self._is_market_local_today(spec, now):
                continue
            key = (station_id, spec.local_date)
            if key in seen:
                continue
            seen.add(key)
            keys.append(
                (station_id, spec.local_date, spec.timezone, spec.hourly_data_only)
            )
        return keys[: self._settings.weather_gov_timeseries_max_stations]

    def _priority_intl_timeseries_stations(self, now: datetime) -> set[str]:
        """International timeseries stations currently in the hot set.

        These are the ones with an actionable book near their daily extreme, so
        their contractual feed is worth re-reading between full sweeps.
        """

        priority = set(self._priority_observation_station_ids(now))
        return {
            station_id
            for station_id, _, _, _ in self._intl_timeseries_specs(now)
            if station_id in priority
        }

    async def _refresh_intl_timeseries(
        self, now: datetime, *, only_stations: set[str] | None = None
    ) -> None:
        """Refresh contractual extrema for international timeseries markets.

        A full sweep (``only_stations is None``) re-reads every station and
        prunes the cache to the active market set. A priority pass restricts the
        read to the hot stations passed in and leaves the rest of the cache
        untouched, so a live international book confirms on its own contractual
        feed without waiting for the next full sweep.
        """

        if self._weather_gov_timeseries is None:
            return
        keys = self._intl_timeseries_specs(now)
        if only_stations is None:
            self._paper_intl_timeseries_station_count = len(
                {station for station, _, _, _ in keys}
            )
        else:
            keys = [key for key in keys if key[0] in only_stations]
        if not keys:
            if only_stations is None:
                self._intl_timeseries_extrema_cache = {}
                self._paper_intl_timeseries_refresh_error = None
                self._paper_intl_timeseries_last_refresh_at = now
            return
        results = await asyncio.gather(
            *(
                self._weather_gov_timeseries.daily_extrema(
                    station_id=station_id,
                    timezone=timezone,
                    local_date=local_date,
                    hourly_only=hourly_only,
                )
                for station_id, local_date, timezone, hourly_only in keys
            ),
            return_exceptions=True,
        )
        failures: list[str] = []
        for (station_id, local_date, _, _), result in zip(keys, results, strict=True):
            if isinstance(result, BaseException):
                failures.append(f"{station_id}:{type(result).__name__}")
                continue
            self._intl_timeseries_extrema_cache[(station_id, local_date)] = (
                StationExtrema(
                    station_id=station_id,
                    local_date=local_date,
                    maximum_celsius=result.maximum_celsius,
                    minimum_celsius=result.minimum_celsius,
                    latest_received_at=result.fetched_at,
                    latest_observed_at=result.latest_observed_at,
                    latest_provider_received_at=result.fetched_at,
                    latest_source=self._weather_gov_timeseries.name,
                )
            )
        if only_stations is None:
            # Only the full sweep owns cache pruning and the health string; a
            # priority pass touches just its own stations and a transient miss
            # there simply ages out through latest_received_at.
            active = {
                (station_id, local_date)
                for station_id, local_date, _, _ in keys
            }
            self._intl_timeseries_extrema_cache = {
                key: value
                for key, value in self._intl_timeseries_extrema_cache.items()
                if key in active
            }
            self._paper_intl_timeseries_refresh_error = (
                ",".join(sorted(failures)[:10]) or None
            )
        self._paper_intl_timeseries_last_refresh_at = now

    def _hko_market_live(self, now: datetime) -> bool:
        """Whether any Hong Kong Observatory market is live for its local day."""

        return any(
            spec.station_id == HKO_STATION_ID and self._is_market_local_today(spec, now)
            for spec in self._read_model.specs.values()
        )

    async def _refresh_hko_weather(self, now: datetime) -> None:
        if self._hko is None or not self._hko_market_live(now):
            return
        try:
            observations = await self._hko.latest_observations(now)
        except WeatherProviderError as exc:
            self._paper_hko_refresh_error = type(exc).__name__
            logger.warning("Hong Kong Observatory refresh unavailable: %s", exc)
            return
        self._paper_hko_refresh_error = None
        weather_changed, changed_station_ids = self._ingest_weather_observations(
            observations, now
        )
        self._paper_hko_last_refresh_at = now
        if weather_changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    async def _run_tgftp_cycle(self) -> None:
        """Tail the whole-world METAR cycle files every second."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_tgftp_cycle(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the fast feed alive
                self._paper_tgftp_cycle_error = type(exc).__name__
                logger.warning("tgftp cycle tail error: %s", type(exc).__name__)
            await asyncio.sleep(float(self._settings.tgftp_cycle_poll_seconds))

    async def _refresh_tgftp_cycle(self, now: datetime) -> None:
        assert self._tgftp_cycle is not None
        station_ids = {
            station_id
            for station_id in self._active_observation_station_ids(now)
            if self._is_icao_station(station_id)
        }
        if not station_ids:
            return
        observations = await self._tgftp_cycle.poll(now, station_ids)
        self._paper_tgftp_cycle_last_poll_at = now
        self._paper_tgftp_cycle_error = self._tgftp_cycle.last_error
        if not observations:
            return
        self._paper_tgftp_cycle_rows += len(observations)
        weather_changed, changed_station_ids = self._ingest_weather_observations(
            observations, now
        )
        if weather_changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    async def _run_hko_weather(self) -> None:
        """Poll the Observatory's own CSVs apart from the trading cycle."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_hko_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the independent task alive
                self._paper_hko_refresh_error = type(exc).__name__
                logger.warning("Hong Kong Observatory loop error: %s", type(exc).__name__)
            await asyncio.sleep(float(self._settings.hko_refresh_seconds))

    async def _run_intl_timeseries(self) -> None:
        """Poll the international contractual feed apart from the trading cycle.

        A full sweep every ``weather_gov_timeseries_refresh_seconds`` keeps the
        whole universe current; between sweeps a short tick re-reads only the
        hot international stations so a live book there confirms in ~15s rather
        than waiting up to a full sweep.
        """

        while True:
            now = datetime.now(UTC)
            try:
                full_due = (
                    self._intl_timeseries_full_refreshed_at is None
                    or (
                        now - self._intl_timeseries_full_refreshed_at
                    ).total_seconds()
                    >= self._settings.weather_gov_timeseries_refresh_seconds
                )
                if full_due:
                    await self._refresh_intl_timeseries(now)
                    self._intl_timeseries_full_refreshed_at = now
                else:
                    priority = self._priority_intl_timeseries_stations(now)
                    self._paper_intl_timeseries_priority_station_count = len(priority)
                    if priority:
                        await self._refresh_intl_timeseries(
                            now, only_stations=priority
                        )
            except Exception as exc:  # noqa: BLE001 - keep the feed task alive
                self._paper_intl_timeseries_refresh_error = type(exc).__name__
                logger.warning(
                    "international timeseries refresh unavailable; "
                    "METAR remains active: %s",
                    exc,
                )
            await asyncio.sleep(
                float(
                    self._settings.weather_gov_timeseries_priority_refresh_seconds
                )
            )

    async def _refresh_twc_weather(
        self, now: datetime, station_ids: list[str]
    ) -> None:
        if self._twc_weather is None:
            return
        try:
            observations = await self._twc_weather.latest_observations_for_stations(
                station_ids
            )
        except WeatherProviderError as exc:
            self._paper_twc_weather_refresh_error = type(exc).__name__
            raise

        changed_station_ids: set[str] = set()
        for observation in observations:
            station_id = observation.station_id.upper()
            previous = self._twc_weather_cache.get(station_id)
            if previous is not None and observation.observed_at < previous.observed_at:
                continue
            # A changing CoD validTime with the same rounded temperature is not
            # a new station event. Trigger WU only on a changed observed value.
            if (
                previous is not None
                and observation.temperature_celsius != previous.temperature_celsius
            ):
                changed_station_ids.add(station_id)
            self._twc_weather_cache[station_id] = observation

        if changed_station_ids and self._primary_source_full_refreshed_at is not None:
            retry_until = now + timedelta(
                seconds=self._settings.paper_primary_source_retry_seconds
            )
            for station_id in changed_station_ids:
                self._primary_source_retry_until[station_id] = retry_until
        if changed_station_ids:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()
        self._paper_twc_weather_refresh_error = None
        self._twc_weather_refreshed_at = now

    @staticmethod
    def _record_primary_sample(samples: list[float], value: float) -> None:
        """Keep a bounded, recent window so the averages track current health."""

        samples.append(value)
        if len(samples) > 200:
            del samples[:-200]

    async def _refresh_primary_sources(
        self, now: datetime, *, station_ids: set[str] | None
    ) -> None:
        active = self._active_primary_source_specs(now)
        if station_ids is not None:
            normalized = {station_id.upper() for station_id in station_ids}
            active = {key: spec for key, spec in active.items() if key[0] in normalized}
        self._paper_primary_source_station_count = len(active)
        if not active:
            if station_ids is None:
                self._primary_source_full_refreshed_at = now
            return

        semaphore = asyncio.Semaphore(4)

        async def fetch(
            key: tuple[str, date], spec: ResolutionSpec
        ) -> tuple[tuple[str, date], PrimaryDailyExtrema]:
            assert spec.resolution_source is not None
            assert spec.timezone is not None
            async with semaphore:
                started = perf_counter()
                extrema = await self._primary_weather.daily_extrema(
                    source_url=spec.resolution_source,
                    station_id=key[0],
                    timezone=spec.timezone,
                    local_date=key[1],
                )
                self._record_primary_sample(
                    self._primary_source_fetch_ms, (perf_counter() - started) * 1000
                )
            return key, extrema

        results = await asyncio.gather(
            *(fetch(key, spec) for key, spec in active.items()),
            return_exceptions=True,
        )
        changed_station_ids: set[str] = set()
        failures: list[str] = []
        for key, result in zip(active, results, strict=True):
            station_id, local_date = key
            self._primary_source_last_station_refresh[station_id] = now
            if isinstance(result, BaseException):
                failures.append(f"{station_id}:{type(result).__name__}")
                self._primary_source_retry_until[station_id] = now + timedelta(
                    seconds=self._settings.paper_primary_source_retry_seconds
                )
                continue
            _, primary = result
            marked_at = self._primary_source_marked_at.pop(station_id, None)
            if marked_at is not None:
                self._record_primary_sample(
                    self._primary_source_trigger_delays,
                    (now - marked_at).total_seconds(),
                )
            # How stale the contractual page's own newest row is at fetch time.
            # A large value here is the provider publishing late, which no
            # change on this side can recover.
            self._record_primary_sample(
                self._primary_source_page_lags,
                (primary.fetched_at - primary.latest_observed_at).total_seconds(),
            )
            converted = StationExtrema(
                station_id=station_id,
                local_date=local_date,
                maximum_celsius=primary.maximum_celsius,
                minimum_celsius=primary.minimum_celsius,
                latest_received_at=primary.fetched_at,
                latest_observed_at=primary.latest_observed_at,
                latest_provider_received_at=primary.fetched_at,
                latest_source=self._primary_weather.name,
            )
            previous = self._primary_extrema_cache.get(key)
            self._primary_extrema_cache[key] = converted
            if previous is None or (
                previous.maximum_celsius != converted.maximum_celsius
                or previous.minimum_celsius != converted.minimum_celsius
            ):
                changed_station_ids.add(station_id)

        active_keys = set(self._active_primary_source_specs(now))
        self._primary_extrema_cache = {
            key: value for key, value in self._primary_extrema_cache.items() if key in active_keys
        }
        if station_ids is None:
            self._primary_source_full_refreshed_at = now
        self._paper_primary_source_refresh_error = ",".join(sorted(failures)[:10]) or None
        if len(failures) < len(active):
            self._paper_primary_source_last_success_at = now
        disagreements = 0
        for (station_id, local_date), primary_extrema in self._primary_extrema_cache.items():
            spec = active.get((station_id, local_date))
            if spec is None or spec.timezone is None:
                continue
            secondary_extrema = self._extrema(station_id, spec.timezone, local_date)
            if secondary_extrema is None:
                continue
            tolerance = self._settings.paper_primary_source_max_disagreement_celsius
            if (
                abs(primary_extrema.maximum_celsius - secondary_extrema.maximum_celsius) > tolerance
                or abs(primary_extrema.minimum_celsius - secondary_extrema.minimum_celsius)
                > tolerance
            ):
                disagreements += 1
        self._paper_primary_source_disagreement_count = disagreements
        if changed_station_ids:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()
