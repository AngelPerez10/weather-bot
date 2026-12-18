"""Fast observation lanes, station priority and ingestion."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from weather_trader.analysis.race_log import RaceMarket
from weather_trader.domain.models import HKO_STATION_ID, Observation
from weather_trader.paper import PaperCandidate
from weather_trader.runtime_parts.extrema import ExtremaLayer
from weather_trader.weather import AviationWeatherProvider, WeatherProviderError
from weather_trader.weather.hko import HkoObservationProvider

logger = logging.getLogger("weather_trader.runtime")


class ObservationsLayer(ExtremaLayer):
    """Fast observation lanes, station priority and ingestion."""

    def _prioritize_official_copy(self, row: Observation) -> None:
        if row.source not in {"nws_tgftp_metar", "checkwx_metar"}:
            return
        station = row.station_id.upper()
        if not self._is_icao_station(station):
            return
        if not 0 <= (row.received_at - row.observed_at).total_seconds() <= 600:
            return
        self._pending_official[station] = max(
            self._pending_official.get(station, row.observed_at), row.observed_at
        )
        if hasattr(self, "_official_wakeup"):
            self._official_wakeup.set()

    async def _run_official_followup(self) -> None:
        """Batch early indications and learned arrival windows into one AWC request."""
        while True:
            try:
                await asyncio.wait_for(self._official_wakeup.wait(), timeout=5)
            except TimeoutError:
                pass
            self._official_wakeup.clear()
            try:
                await self._follow_up_official(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the official poller running
                self._official_error = type(exc).__name__
            # Even a flood of hints cannot bypass this pacing.
            await asyncio.sleep(4)

    async def _follow_up_official(self, now: datetime) -> None:
        for station, observed in list(self._pending_official.items()):
            if (now - observed).total_seconds() > 900:
                self._pending_official.pop(station)
        if not self._read_model.markets or self._weather_refreshed_at is None:
            return
        windows = self._publish_window_station_ids(now)
        targets = list(dict.fromkeys([*self._pending_official, *windows]))
        due = [
            station for station in targets
            if any(
                item.spec.routine_metar_only and self._is_market_local_today(item.spec, now)
                for item in self._contracts().by_station.get(station, ())
            )
        ][:min(24, self._settings.paper_hot_weather_window_max_stations)]
        if not due:
            return
        observations = await self._weather.observations_for_stations(due, hours=2)
        self._official_refreshes += 1
        self._official_error = None
        changed, stations = self._ingest_weather_observations(observations, datetime.now(UTC))
        if changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(stations)
            self._paper_cycle_wakeup.set()

    async def _run_hot_weather(self) -> None:
        """Keep the bounded first-mover METAR lane outside slower preload work."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_hot_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the independent task alive
                self._paper_hot_weather_refresh_error = type(exc).__name__
                logger.warning(
                    "Priority METAR loop unavailable; full NOAA refresh remains active: %s",
                    type(exc).__name__,
                )
            try:
                await asyncio.wait_for(
                    self._paper_hot_weather_wakeup.wait(),
                    timeout=self._settings.paper_hot_weather_refresh_seconds,
                )
            except TimeoutError:
                pass
            finally:
                self._paper_hot_weather_wakeup.clear()

    async def _refresh_weather(self, now: datetime) -> None:
        station_ids = self._active_observation_station_ids(now)
        # Only this provider's own rows prove the station's history is loaded.
        # The fast loops (tgftp/synoptic/checkwx) start alongside this one and
        # each drops a single *latest* row into the cache first, which used to
        # make a freshly restarted process treat every station as already
        # bootstrapped and fetch just two hours -- the day's earlier minimum
        # was then simply missing until the next restart. The same test sizes
        # the window after a restore: a station whose newest row is older than
        # the incremental window gets the gap refetched instead.
        latest_by_station: dict[str, datetime] = {}
        for (cached_station, _), observation in self._weather_cache.items():
            if observation.source != self._weather.name:
                continue
            previous = latest_by_station.get(cached_station)
            if previous is None or observation.observed_at > previous:
                latest_by_station[cached_station] = observation.observed_at
        groups: dict[int, list[str]] = {}
        bootstrap_count = 0
        for station_id in station_ids:
            latest = latest_by_station.get(station_id)
            if latest is None:
                hours = 48
                bootstrap_count += 1
            else:
                gap_hours = (now - latest).total_seconds() / 3600
                hours = max(2, min(48, int(gap_hours) + 2))
            groups.setdefault(hours, []).append(station_id)
        self._paper_weather_bootstrap_station_count = bootstrap_count
        self._paper_weather_incremental_station_count = len(station_ids) - bootstrap_count

        async def fetch_group(ids: list[str], hours: int) -> list[Observation]:
            if not ids:
                return []
            return await self._weather.observations_for_stations(ids, hours=hours)

        results = await asyncio.gather(
            *(fetch_group(ids, hours) for hours, ids in sorted(groups.items()) if ids),
            return_exceptions=True,
        )
        observations: list[Observation] = []
        failures: list[str] = []
        for result in results:
            if isinstance(result, BaseException):
                failures.append(type(result).__name__)
            else:
                observations.extend(result)
        if failures:
            # Successful station groups still update. Cached reports remain
            # available when another chunk has a transient provider failure.
            self._paper_weather_refresh_error = ",".join(sorted(set(failures)))
            logger.warning(
                "Weather refresh partially unavailable: %s",
                self._paper_weather_refresh_error,
            )
        else:
            self._paper_weather_refresh_error = None
        weather_changed, changed_station_ids = self._ingest_weather_observations(observations, now)
        self._weather_refreshed_at = now
        # Keep scheduling attempts separate from the time of a successful update.
        if observations or not failures:
            self._paper.last_weather_at = now
        if weather_changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    async def _refresh_fast_weather(self, now: datetime) -> None:
        if self._fast_weather is None:
            return
        station_ids = self._priority_observation_station_ids(
            now,
            limit=self._fast_weather.station_limit,
        )
        self._paper_fast_weather_station_count = len(station_ids)
        try:
            observations = await self._fast_weather.latest_observations_for_stations(station_ids)
        except WeatherProviderError as exc:
            self._paper_fast_weather_refresh_error = type(exc).__name__
            logger.warning(
                "Fast METAR refresh unavailable; NOAA remains active: %s",
                type(exc).__name__,
            )
        else:
            self._paper_fast_weather_refresh_error = None
            weather_changed, changed_station_ids = self._ingest_weather_observations(
                observations, now
            )
            if weather_changed:
                self._paper_entry_inputs_revision += 1
                self._paper_pending_entry_station_ids.update(changed_station_ids)
                self._paper_cycle_wakeup.set()
        finally:
            self._fast_weather_refreshed_at = now

    async def _hot_weather_observations(
        self, station_ids: list[str]
    ) -> list[Observation]:
        """Latest priority reports from the fastest source configured.

        tgftp measured 21-87s ahead of the AWC API on the same reports, so the
        most latency-critical loop in the bot reads it first. AWC stays as the
        fallback, so a fast-lane outage costs this loop latency rather than
        stopping it, and deployments without a fast lane keep today's behaviour.
        """

        if self._fast_weather is not None:
            try:
                return await self._fast_weather.latest_observations_for_stations(
                    station_ids
                )
            except WeatherProviderError as exc:
                logger.warning(
                    "Priority METAR refresh degraded to AWC: %s", type(exc).__name__
                )
        return await self._weather.observations_for_stations(station_ids, hours=2)

    def _learn_publish_minute(self, observation: Observation, now: datetime) -> None:
        """Remember the minute of the hour a fresh report reached us.

        Only a report that is new *and* recent counts: history back-fills carry
        old observation times and would teach the fetch time, not the station's
        publishing rhythm.
        """

        station_id = observation.station_id.upper()
        if not self._is_icao_station(station_id):
            return
        age = (observation.received_at - observation.observed_at).total_seconds()
        if age < 0 or age > self._PUBLISH_FRESH_SECONDS:
            return
        if (now - observation.observed_at).total_seconds() > self._PUBLISH_FRESH_SECONDS:
            return
        minutes = self._publish_minutes.setdefault(
            station_id, deque(maxlen=self._PUBLISH_SAMPLES)
        )
        minutes.append(now.minute + now.second / 60)

    def _seed_publish_minutes(self) -> None:
        """Rebuild the learned rhythm from the restored observation cache."""

        for (station_id, _), observation in sorted(
            self._weather_cache.items(), key=lambda item: item[1].received_at
        ):
            if not self._is_icao_station(station_id.upper()):
                continue
            age = (observation.received_at - observation.observed_at).total_seconds()
            if 0 <= age <= self._PUBLISH_FRESH_SECONDS:
                minutes = self._publish_minutes.setdefault(
                    station_id.upper(), deque(maxlen=self._PUBLISH_SAMPLES)
                )
                received = observation.received_at
                minutes.append(received.minute + received.second / 60)

    def _publish_window_station_ids(self, now: datetime) -> list[str]:
        """Stations about to publish, ordered by how close they are to it.

        A station is "due" when the current minute of the hour sits in the
        window [expected - before, expected + after] of any minute at which
        its recent reports arrived, so one station with two rhythms (:20 and
        :50) is watched around both.
        """

        settings = self._settings
        if not settings.paper_hot_weather_window_enabled:
            return []
        if not self._publish_minutes_seeded:
            self._seed_publish_minutes()
            self._publish_minutes_seeded = True
        current = now.minute + now.second / 60
        before = float(settings.paper_hot_weather_window_before_minutes)
        after = float(settings.paper_hot_weather_window_after_minutes)
        active = set(self._active_observation_station_ids(now))
        due: list[tuple[float, str]] = []
        for station_id, minutes in self._publish_minutes.items():
            if station_id not in active or len(minutes) < settings.paper_hot_weather_window_min_samples:
                continue
            best: float | None = None
            for expected in minutes:
                # Signed distance from the expected minute, folded into (-30, 30].
                delta = (current - expected + 30) % 60 - 30
                if -before <= delta <= after:
                    distance = abs(delta)
                    best = distance if best is None else min(best, distance)
            if best is not None:
                due.append((best, station_id))
        due.sort()
        return [station_id for _, station_id in due]

    async def _refresh_hot_weather(self, now: datetime) -> None:
        """Poll only the highest-priority official stations on the fast loop."""

        station_ids = self._priority_observation_station_ids(now)
        window = [
            station_id
            for station_id in self._publish_window_station_ids(now)
            if station_id not in station_ids
        ][: self._settings.paper_hot_weather_window_max_stations]
        self._paper_hot_weather_window_station_count = len(window)
        station_ids = station_ids + window
        self._paper_hot_weather_station_count = len(station_ids)
        if not station_ids:
            self._hot_weather_refreshed_at = now
            return
        try:
            observations = await self._hot_weather_observations(station_ids)
        except WeatherProviderError as exc:
            self._paper_hot_weather_refresh_error = type(exc).__name__
            logger.warning("Priority METAR refresh unavailable: %s", type(exc).__name__)
        else:
            self._paper_hot_weather_refresh_error = None
            weather_changed, changed_station_ids = self._ingest_weather_observations(
                observations, now
            )
            if weather_changed:
                self._paper_entry_inputs_revision += 1
                self._paper_pending_entry_station_ids.update(changed_station_ids)
                self._paper_cycle_wakeup.set()
        finally:
            self._hot_weather_refreshed_at = now

    @staticmethod
    def _is_icao_station(station_id: str) -> bool:
        """Only four-letter ICAO ids may reach the METAR providers; a single odd
        id (the Observatory's "HKO") makes tgftp reject the whole batch."""

        return (
            len(station_id) == 4
            and station_id.isalpha()
            and station_id not in {"NOAA", "METAR"}
        )

    def _active_observation_station_ids(self, now: datetime) -> list[str]:
        return sorted(
            {
                spec.station_id.upper()
                for spec in self._read_model.specs.values()
                if self._is_market_local_today(spec, now)
                and spec.station_id
                and len(spec.station_id) == 4
                and spec.station_id.isalpha()
                and spec.station_id not in {"NOAA", "METAR"}
            }
        )

    def _priority_observation_station_ids(
        self, now: datetime, *, limit: int | None = None
    ) -> list[str]:
        """Rank a bounded hot set by executable price and city-local timing."""

        maximum = limit or self._settings.paper_hot_weather_station_count
        promoted_until = {
            station_id: expires_at
            for station_id, expires_at in getattr(
                self, "_paper_promoted_station_until", {}
            ).items()
            if expires_at > now
        }
        self._paper_promoted_station_until = promoted_until
        selected = [
            station_id
            for station_id, _ in sorted(
                promoted_until.items(), key=lambda item: item[1], reverse=True
            )[:maximum]
        ]
        # Ensemble pre-positioning: a bounded few stations a fresh forecast is
        # already confident about, but the order book has not priced, join the
        # hot lane so the real sealed reading is picked up faster. Advisory
        # only -- this reorders polling, it touches nothing in the entry path,
        # and paper_forecast_hot_promotion_max_stations keeps it from crowding
        # out stations whose real books are moving.
        forecast_hot: list[str] = []
        forecast_budget = self._settings.paper_forecast_hot_promotion_max_stations
        if self._settings.paper_forecast_hot_promotion_enabled and forecast_budget:
            forecast_hot = [
                station_id
                for station_id in self._forecast_hot_station_ids(now)
                if station_id not in selected
            ][:forecast_budget]
        scores: dict[str, tuple[int, Decimal, Decimal]] = {}
        for candidate in self._paper_candidates.values():
            station_id = (candidate.spec.station_id or "").upper()
            if (
                not station_id
                or not self._is_icao_station(station_id)
                or not self._is_market_local_today(candidate.spec, now)
            ):
                continue
            ask = candidate.book.best_ask
            actionable = int(
                ask is not None
                and self._settings.paper_reference_entry_floor
                <= ask
                <= self._settings.paper_max_entry_price
            )
            local_priority = self._paper._local_time_priority(candidate, now)
            price_distance = (
                -abs(ask - self._settings.paper_reference_target_entry)
                if ask is not None
                else Decimal(-1)
            )
            score = (actionable, local_priority, price_distance)
            previous = scores.get(station_id)
            if previous is None or score > previous:
                scores[station_id] = score
        if not scores:
            fallback = [
                item
                for item in self._active_observation_station_ids(now)
                if item not in selected and item not in forecast_hot
            ]
            return (selected + forecast_hot + fallback)[:maximum]
        ranked = [
            station_id
            for station_id, _ in sorted(
                scores.items(), key=lambda item: item[1], reverse=True
            )
            if station_id not in selected and station_id not in forecast_hot
        ]
        # Order: real recent book moves, then the bounded forecast pre-position,
        # then book-score ranked. forecast_hot is already capped, so book
        # signals always keep the remaining slots.
        return (selected + forecast_hot + ranked)[:maximum]

    def _forecast_hot_station_ids(self, now: datetime) -> list[str]:
        """Stations whose fresh ensemble is already confident about an outcome
        the order book has not priced yet.

        Advisory only: these join the low-latency observation lane so a real
        sealed reading is picked up sooner. Nothing here can authorize an
        entry, and a stale/absent forecast simply contributes no stations.
        """

        threshold = self._settings.paper_forecast_hot_promotion_probability
        min_ask = self._settings.paper_forecast_hot_promotion_min_ask
        max_ask = self._settings.paper_forecast_hot_promotion_max_ask
        max_age = self._settings.paper_forecast_max_age_seconds
        best_confidence: dict[str, Decimal] = {}
        for candidate in self._paper_candidates.values():
            station_id = (candidate.spec.station_id or "").upper()
            if (
                not station_id
                or not self._is_icao_station(station_id)
                or candidate.forecast is None
                or not self._is_market_local_today(candidate.spec, now)
            ):
                continue
            if (
                now - candidate.forecast.generated_at
            ).total_seconds() > max_age:
                continue
            ask = candidate.book.best_ask
            if ask is None or ask < min_ask or ask > max_ask:
                continue
            probability_yes = self._paper._forecast_probability_yes(candidate)
            if probability_yes is None:
                continue
            confidence = max(probability_yes, Decimal(1) - probability_yes)
            if confidence < threshold:
                continue
            if confidence > best_confidence.get(station_id, Decimal(-1)):
                best_confidence[station_id] = confidence
        # Most confident first, so a bounded slice keeps the strongest signals.
        return [
            station_id
            for station_id, _ in sorted(
                best_confidence.items(), key=lambda item: item[1], reverse=True
            )
        ]

    def _promote_actionable_stations(
        self, candidates: list[PaperCandidate], now: datetime
    ) -> None:
        """Move newly actionable books into the low-latency weather lane."""

        promoted_until = getattr(self, "_paper_promoted_station_until", {})
        promotion_deadline = now + timedelta(
            seconds=self._settings.paper_actionable_station_promotion_seconds
        )
        newly_promoted = False
        for candidate in candidates:
            station_id = (candidate.spec.station_id or "").upper()
            ask = candidate.book.best_ask
            spread = candidate.book.spread
            if (
                not station_id
                or not self._is_icao_station(station_id)
                or not self._is_market_local_today(candidate.spec, now)
                or not candidate.book.synchronized
                or ask is None
                or ask < self._settings.paper_reference_entry_floor
                or ask > self._settings.paper_max_entry_price
                or spread is None
                or spread > self._settings.paper_max_entry_spread
            ):
                continue
            previous_deadline = promoted_until.get(station_id)
            if previous_deadline is None or previous_deadline <= now:
                newly_promoted = True
                self._paper_actionable_station_promotions = (
                    getattr(self, "_paper_actionable_station_promotions", 0) + 1
                )
            promoted_until[station_id] = max(
                previous_deadline or promotion_deadline,
                promotion_deadline,
            )
        self._paper_promoted_station_until = promoted_until
        wakeup = getattr(self, "_paper_hot_weather_wakeup", None)
        if newly_promoted and wakeup is not None:
            wakeup.set()

    def _ingest_weather_observations(
        self, observations: Sequence[Observation], now: datetime
    ) -> tuple[bool, set[str]]:
        weather_changed = False
        changed_station_ids: set[str] = set()
        arrivals: dict[str, set[datetime]] = {}
        for observation in observations:
            key = (observation.station_id.upper(), observation.observed_at)
            # A repeat of the same report still proves the feed answered just
            # now. Recorded before the equivalence check below, which keeps the
            # first-arrival timestamp intact for first-mover measurement.
            confirmation_key = (key[0], observation.source)
            self._weather_confirmed_at[confirmation_key] = max(
                now, observation.received_at, self._weather_confirmed_at.get(confirmation_key, now)
            )
            previous = self._weather_cache.get(key)
            if previous is None:
                self._learn_publish_minute(observation, observation.received_at)
                self._prioritize_official_copy(observation)
            if observation.source == AviationWeatherProvider.name:
                pending = self._pending_official.get(key[0])
                if pending and key[1] >= pending:
                    self._pending_official.pop(key[0], None)
            official = observation.source == AviationWeatherProvider.name or (
                observation.source == HkoObservationProvider.name
                and observation.report_type == "HKO_1MIN"
            )
            if official and (previous is None or previous.source != observation.source):
                arrivals.setdefault(key[0], set()).add(key[1])
            # Routine-METAR markets settle on AWC's copy, the only feed that
            # labels METAR vs SPECI. Never let a bare tgftp/CheckWX copy of the
            # same report replace it, and let AWC's copy replace theirs -- keeping
            # the first arrival so first-mover timing is unchanged.
            if previous is not None and previous.source != observation.source:
                awc = AviationWeatherProvider.name
                if previous.source == awc:
                    continue
                if observation.source == awc:
                    self._weather_cache[key] = observation.model_copy(
                        update={
                            "received_at": min(previous.received_at, observation.received_at),
                            "source_first_received_at": observation.received_at,
                        }
                    )
                    weather_changed = True
                    changed_station_ids.add(observation.station_id.upper())
                    continue
            # Preserve the first arrival of an identical report. Alternating
            # CheckWX and NOAA copies must not fabricate a new observation
            # event or reset the first-mover timer.
            equivalent = bool(
                previous is not None
                and previous.temperature_celsius == observation.temperature_celsius
                and previous.raw_report == observation.raw_report
                and previous.report_type == observation.report_type
                and previous.quality_flags == observation.quality_flags
                and previous.corrected == observation.corrected
            )
            if equivalent:
                continue
            meaningful_change = previous is None or any(
                (
                    previous.temperature_original != observation.temperature_original,
                    previous.original_unit != observation.original_unit,
                    previous.temperature_celsius != observation.temperature_celsius,
                    previous.raw_report != observation.raw_report,
                    previous.report_type != observation.report_type,
                    previous.quality_flags != observation.quality_flags,
                    previous.corrected != observation.corrected,
                )
            )
            if meaningful_change:
                self._weather_cache[key] = observation
                weather_changed = True
                changed_station_ids.add(observation.station_id.upper())
        cutoff = now - timedelta(hours=54)
        pruned = {
            key: value for key, value in self._weather_cache.items() if value.observed_at >= cutoff
        }
        if weather_changed or len(pruned) != len(self._weather_cache):
            self._weather_cache_revision = getattr(self, "_weather_cache_revision", 0) + 1
        self._weather_cache = pruned
        if (
            changed_station_ids
            and getattr(self, "_primary_source_full_refreshed_at", None) is not None
        ):
            # Only a station with an active Wunderground-page contract will
            # ever be picked up by _refresh_primary_sources, which filters to
            # that source alone. Marking every changed station regardless left
            # every NOAA-timeseries station (93% of markets, confirmed instead
            # through the METAR itself) parked here permanently: never fetched,
            # never popped, inflating the pending count without meaning
            # anything.
            contractual_station_ids = {
                station_id for station_id, _ in self._active_primary_source_specs(now)
            }
            retry_until = now + timedelta(seconds=self._settings.paper_primary_source_retry_seconds)
            marked_at = getattr(self, "_primary_source_marked_at", None)
            for station_id in changed_station_ids & contractual_station_ids:
                self._primary_source_retry_until[station_id] = retry_until
                # First mark wins: re-marking on a later report would hide how
                # long the original one waited for its confirmation.
                if marked_at is not None:
                    marked_at.setdefault(station_id, now)
        if arrivals and self._race_log is not None:
            try:
                self._observe_race(arrivals, datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - measurement only
                logger.warning("Race log unavailable: %s", type(exc).__name__)
        return weather_changed, changed_station_ids

    def _observe_race(self, arrivals: dict[str, set[datetime]], now: datetime) -> None:
        """Only original contract rows can start a measurement or a trial."""
        log = self._race_log
        if log is None:
            return
        views: dict[tuple[str, str, date, bool], list[Observation]] = {}
        for station, arrived in arrivals.items():
            for item in self._contracts().by_station.get(station, ()):
                spec = item.spec
                if not spec.timezone or not spec.local_date or not self._is_market_local_today(spec, now):
                    continue
                source = (spec.resolution_source or "").casefold()
                if spec.routine_metar_only:
                    if "aviationweather.gov" not in source:
                        continue
                elif station != HKO_STATION_ID or "weather.gov.hk" not in source:
                    # Aggregate extrema alone cannot tell us the crossing time.
                    continue
                key = (station, spec.timezone, spec.local_date, spec.routine_metar_only)
                if key not in views:
                    zone = ZoneInfo(spec.timezone)
                    daily = [
                        row for row in self._weather_rows_for_station(station)
                        if row.observed_at.astimezone(zone).date() == spec.local_date
                    ]
                    if spec.routine_metar_only:
                        daily = self._routine_metar_rows(daily)
                    else:
                        # An old daily max/min disproves novelty, but its synthetic
                        # one-second offset cannot timestamp a new trading chance.
                        daily = [
                            row for row in daily if row.source == HkoObservationProvider.name
                            and (row.report_type == "HKO_1MIN"
                                 or row.observed_at < min(arrived) - timedelta(seconds=2))
                        ]
                    views[key] = sorted(daily, key=lambda row: row.observed_at)
                market = RaceMarket(
                    item.market.market_id, item.market.question, station, item.represented,
                    item.yes_token, item.no_token, spec.routine_metar_only,
                )
                crossing = log.first_crossing(market, views[key], arrived, now)
                if crossing is None:
                    continue
                book = self._raw_book(crossing.token)
                if log.record(crossing, book) and self._on_crossing is not None:
                    self._on_crossing(crossing, book)
