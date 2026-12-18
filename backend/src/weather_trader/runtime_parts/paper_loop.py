"""The paper cycle, its scheduling and market resolutions."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from time import perf_counter

from weather_trader.discovery.gamma import MarketResolution
from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec
from weather_trader.market_data import MarketWebSocketClient, merge_complementary_liquidity
from weather_trader.paper import PaperCandidate, StationExtrema
from weather_trader.runtime_parts.batches import _PaperPersistenceBatch
from weather_trader.runtime_parts.discovery import DiscoveryLayer
from weather_trader.runtime_parts.persistence import PersistenceLayer
from weather_trader.runtime_parts.telegram import TelegramLayer
from weather_trader.runtime_parts.weather_sources import WeatherSourcesLayer
from weather_trader.signals.temperature_market import QuestionTemperatureRange

logger = logging.getLogger("weather_trader.runtime")


class PaperLoopLayer(TelegramLayer, WeatherSourcesLayer, DiscoveryLayer, PersistenceLayer):
    """The paper cycle, its scheduling and market resolutions."""

    async def _run_paper(self) -> None:
        while True:
            # Clear before the cycle so an observation arriving during the
            # cycle remains set and triggers another pass immediately after it.
            self._paper_cycle_wakeup.clear()
            try:
                if not self._read_model.markets:
                    await self.refresh()
                await self.paper_cycle()
            except Exception as exc:
                self._paper.last_error = type(exc).__name__
                logger.exception("Paper/shadow cycle failed")
                self._sync_paper_read_model()
            try:
                await asyncio.wait_for(
                    self._paper_cycle_wakeup.wait(),
                    timeout=self._settings.paper_cycle_seconds,
                )
            except TimeoutError:
                pass

    async def _run_paper_data(self) -> None:
        """Preload observations and ensembles outside the execution hot path."""

        while True:
            try:
                if self._read_model.markets:
                    async with self._paper_data_lock:
                        now = datetime.now(UTC)
                        if self._fast_weather is not None:
                            station_count = min(
                                len(self._active_observation_station_ids(now)),
                                self._fast_weather.station_limit,
                            )
                            # Only a metered provider needs its calls spread
                            # across the day; an unmetered one runs at the floor.
                            budget = self._fast_weather.daily_request_budget
                            budget_interval = (
                                86_400
                                * self._fast_weather.requests_per_refresh(station_count)
                                / budget
                                if budget
                                else 0.0
                            )
                            fast_interval = max(
                                self._settings.paper_fast_weather_refresh_seconds,
                                budget_interval,
                            )
                            self._paper_fast_weather_effective_interval_seconds = fast_interval
                            if (
                                self._fast_weather_refreshed_at is None
                                or (now - self._fast_weather_refreshed_at).total_seconds()
                                >= fast_interval
                            ):
                                await self._refresh_fast_weather(now)
                        if (
                            self._weather_refreshed_at is None
                            or now - self._weather_refreshed_at
                            >= timedelta(seconds=self._settings.paper_weather_refresh_seconds)
                        ):
                            await self._refresh_weather(now)
                        retry_station_ids = {
                            station_id
                            for station_id, retry_until in (
                                self._primary_source_retry_until.items()
                            )
                            if retry_until >= now
                            and (
                                station_id not in self._primary_source_last_station_refresh
                                or now - self._primary_source_last_station_refresh[station_id]
                                >= timedelta(
                                    seconds=(
                                        self._settings.paper_primary_source_priority_refresh_seconds
                                    )
                                )
                            )
                        }
                        full_primary_due = bool(
                            self._primary_source_full_refreshed_at is None
                            or now - self._primary_source_full_refreshed_at
                            >= timedelta(
                                seconds=(self._settings.paper_primary_source_refresh_seconds)
                            )
                        )
                        if full_primary_due or retry_station_ids:
                            await self._refresh_primary_sources(
                                now,
                                station_ids=None if full_primary_due else retry_station_ids,
                            )
                        active_station_dates = set(self._active_forecast_stations(now))
                        self._forecast_attempted_station_ids.intersection_update(
                            active_station_dates
                        )
                        requestable = self._requestable_forecast_station_ids(now)
                        forecast_due = (
                            self._forecast_refreshed_at is None
                            or now - self._forecast_refreshed_at
                            >= timedelta(
                                seconds=self._forecast_refresh_interval_seconds(now)
                            )
                        )
                        new_forecast_station_ids = {
                            station_id
                            for station_id, _ in requestable
                            - self._forecast_attempted_station_ids
                        }
                        if self._settings.paper_forecast_ensemble_enabled and (
                            forecast_due or new_forecast_station_ids
                        ):
                            await self._refresh_forecasts(
                                now,
                                station_ids=(
                                    None if forecast_due else new_forecast_station_ids
                                ),
                            )
                            await self._persist_forecast_usage_checkpoint()
            except Exception as exc:
                # Cached data remains usable within its normal freshness limits.
                # Provider latency or failure must never freeze book processing.
                self._paper_forecast_refresh_error = type(exc).__name__
                logger.exception("Paper weather/forecast preload failed")
            await asyncio.sleep(self._settings.paper_data_loop_seconds)

    async def _run_paper_resolutions(self) -> None:
        """Reconcile inventory that has left active Gamma discovery."""

        while True:
            try:
                await self._reconcile_paper_resolutions()
            except Exception as exc:
                self._paper_resolution_error = type(exc).__name__
                logger.exception("Paper market resolution reconciliation failed")
            await asyncio.sleep(self._settings.paper_market_resolution_refresh_seconds)

    async def _reconcile_paper_resolutions(self) -> None:
        market_ids = sorted(
            set(self._paper.positions)
            | {
                order.market_id
                for order in self._paper.orders.values()
                if order.status in {"OPEN", "PARTIAL"}
            }
        )
        if not market_ids:
            self._paper_resolution_last_checked_at = datetime.now(UTC)
            self._paper_resolution_error = None
            self._paper_resolution_checked_count = 0
            self._paper_resolution_closed_unresolved_count = 0
            return
        semaphore = asyncio.Semaphore(self._settings.paper_market_resolution_max_concurrency)

        async def fetch(market_id: str) -> MarketResolution:
            async with semaphore:
                return await self._client.get_market_resolution(market_id)

        results = await asyncio.gather(
            *(fetch(market_id) for market_id in market_ids),
            return_exceptions=True,
        )
        checked_at = datetime.now(UTC)
        changed = False
        failures: list[str] = []
        closed_unresolved = 0
        async with self._paper_lock:
            for market_id, result in zip(market_ids, results, strict=True):
                if isinstance(result, BaseException):
                    failures.append(type(result).__name__)
                    continue
                if not result.closed:
                    continue
                status = self._paper.reconcile_closed_market(
                    market_id,
                    result.outcome_prices if result.resolved else {},
                    checked_at,
                )
                if status == "settled_win":
                    self._paper_resolution_settled_wins += 1
                    changed = True
                elif status == "settled_loss":
                    self._paper_resolution_settled_losses += 1
                    changed = True
                elif status == "orders_cancelled":
                    changed = True
                elif status == "closed_unresolved_orders_cancelled":
                    closed_unresolved += 1
                    changed = True
                elif status == "closed_unresolved":
                    closed_unresolved += 1
            self._paper_resolution_last_checked_at = checked_at
            self._paper_resolution_checked_count = len(market_ids)
            self._paper_resolution_closed_unresolved_count = closed_unresolved
            self._paper_resolution_error = ",".join(sorted(set(failures))) or None
            if changed:
                self._sync_paper_read_model()
                self._notify_paper_events()
                batch = self._paper_persistence_batch((), include_state=True)
            else:
                batch = None
        if batch is not None:
            await self._enqueue_persistence(batch)

    async def _run_paper_market_reactor(self) -> None:
        """Evaluate entries and exits on every synchronized CLOB update."""

        streams: tuple[MarketWebSocketClient, ...] = ()
        versions: dict[MarketWebSocketClient, int] = {}
        while True:
            current_streams = tuple(self._market_streams)
            if current_streams != streams:
                streams = current_streams
                versions = {stream: stream.update_version for stream in streams}
            if not streams:
                await asyncio.sleep(0.1)
                continue
            waiters = {
                asyncio.create_task(stream.wait_for_update(versions[stream], timeout=1.0)): stream
                for stream in streams
            }
            done, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            update_detected = False
            for task in done:
                stream = waiters[task]
                previous_version = versions[stream]
                versions[stream] = task.result()
                update_detected = update_detected or versions[stream] != previous_version
            update_detected = update_detected or any(
                stream.update_version != versions.get(stream, 0) for stream in streams
            )
            if update_detected and self._settings.paper_market_reactor_coalesce_ms > 0:
                await asyncio.sleep(self._settings.paper_market_reactor_coalesce_ms / 1000)
            for stream in streams:
                if stream.update_version == versions.get(stream, 0):
                    # A completed timeout has no data; another shard may have
                    # caused this wake-up.
                    updated_token_ids = stream.drain_updated_token_ids()
                else:
                    versions[stream] = stream.update_version
                    updated_token_ids = stream.drain_updated_token_ids()
                if not updated_token_ids:
                    continue
                candidates, books = self._stream_update_candidates(stream, updated_token_ids)
                if not books:
                    continue
                persistence_batch: _PaperPersistenceBatch | None = None
                async with self._paper_lock:
                    reaction_at = datetime.now(UTC)
                    source_timestamp_ms = max(
                        (
                            book.timestamp_ms
                            for book in books.values()
                            if book.timestamp_ms is not None
                        ),
                        default=None,
                    )
                    self._paper_last_reaction_latency_ms = (
                        max(
                            0.0,
                            reaction_at.timestamp() * 1000 - source_timestamp_ms,
                        )
                        if source_timestamp_ms is not None
                        else None
                    )
                    self._paper_last_market_update_at = reaction_at
                    self._paper_market_update_count += 1
                    self._promote_actionable_stations(candidates, reaction_at)
                    entry_block = self._paper_entry_block_reason()
                    changed, signals = self._paper.market_update(
                        candidates,
                        books,
                        reaction_at,
                        stream.drain_trades(),
                        allow_new_entries=entry_block is None,
                        entry_block_reason=entry_block or "operator_paused",
                    )
                    # Order-book telemetry is useful even when no cash/share
                    # state changed; keep the API view current -- but at a
                    # bounded rate, not on literally every event.
                    self._sync_paper_read_model(throttled=True)
                    if changed:
                        self._notify_paper_events()
                        self._maybe_send_daily_summary(reaction_at)
                        audited_signals = self._signal_audit.select(signals)
                        persistence_batch = self._paper_persistence_batch(
                            audited_signals,
                            include_state=True,
                        )
                        logger.info(
                            "Paper market reaction queued latency_ms=%.1f "
                            "positions=%d orders=%d trades=%d",
                            self._paper_last_reaction_latency_ms or 0.0,
                            len(self._paper.positions),
                            len(self._paper.orders),
                            len(self._paper.closed_trades),
                        )
                if persistence_batch is not None:
                    await self._enqueue_persistence(persistence_batch)

    async def paper_cycle(self) -> None:
        cycle_started = perf_counter()
        now = datetime.now(UTC)
        cycle_input_revision = self._paper_entry_inputs_revision
        outcome_pairs = self._outcome_pairs()
        prepared: list[
            tuple[
                DiscoveredMarket,
                ResolutionSpec,
                QuestionTemperatureRange,
                StationExtrema,
                str,
                str,
            ]
        ] = []
        token_ids: list[str] = []
        self._paper_discovered_market_count = sum(
            1 for spec in self._read_model.specs.values() if self._is_market_local_today(spec, now)
        )
        for market in self._read_model.markets.values():
            spec = self._read_model.specs.get(market.market_id)
            if (
                spec is None
                or not self._is_market_local_today(spec, now)
                or not spec.station_id
                or not spec.timezone
            ):
                continue
            represented = self._question_parser.parse(market.question)
            assert spec.local_date is not None
            # Judge an hourly-view market from the same rows its contract
            # reads (see `_compute_extrema`); every other market keeps the
            # full blended history.
            extrema = self._extrema(
                spec.station_id,
                spec.timezone,
                spec.local_date,
                hourly_only=spec.hourly_data_only,
                routine_metar=spec.routine_metar_only,
            )
            no_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "no"),
                None,
            )
            yes_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "yes"),
                None,
            )
            if represented is None or extrema is None or no_outcome is None or yes_outcome is None:
                continue
            prepared.append(
                (
                    market,
                    spec,
                    represented,
                    extrema,
                    no_outcome.token_id,
                    yes_outcome.token_id,
                )
            )
            token_ids.extend((no_outcome.token_id, yes_outcome.token_id))
        self._paper_prepared_market_count = len(prepared)
        self._paper_station_count = len({item[1].station_id for item in prepared})
        self._paper_weather_station_count = len({item[3].station_id for item in prepared})
        retained_token_ids = [position.token_id for position in self._paper.positions.values()] + [
            order.token_id
            for order in self._paper.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
        ]
        retained_stream_token_ids = set(retained_token_ids)
        for token_id in tuple(retained_token_ids):
            pair = outcome_pairs.get(token_id)
            retained_stream_token_ids.update(pair or ())
        token_ids.extend(position.token_id for position in self._paper.positions.values())
        token_ids.extend(
            order.token_id
            for order in self._paper.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
        )
        # A bootstrap cycle can run before the first weather data arrives.
        # An empty request must not delay the first real books by a full interval.
        reconcile_due = bool(token_ids) and (
            self._book_reconciled_at is None
            or now - self._book_reconciled_at
            >= timedelta(seconds=self._settings.paper_book_reconcile_seconds)
        )
        reconciled_now = False
        if reconcile_due:
            try:
                reconciled = await self._clob.books(token_ids)
            except Exception:
                if not self._book_cache:
                    raise
                logger.warning("CLOB REST reconciliation failed; retaining fresh stream cache")
            else:
                self._book_cache.update(
                    {token_id: book.clone() for token_id, book in reconciled.items()}
                )
                for stream in self._market_streams:
                    for token_id, rest_book in reconciled.items():
                        stream_book = stream.books.get(token_id)
                        if stream_book is not None and not stream_book.synchronized:
                            # Repair only the isolated token. Replacing an
                            # entire shard would discard hundreds of valid,
                            # newer WebSocket books.
                            stream.books[token_id] = rest_book.clone()
                self._book_reconciled_at = now
                reconciled_now = True
        wanted_tokens = set(token_ids)
        for stream in self._market_streams:
            stream_validation_ms: int | None = None
            if (
                stream.connected
                and stream.last_message_at is not None
                and now - stream.last_message_at <= timedelta(seconds=15)
            ):
                # PONGs prove that the subscription is alive. A synchronized
                # token that remained silent is still current: Polymarket
                # would have pushed any price mutation over this connection.
                stream_validation_ms = int(now.timestamp() * 1000)
            for token_id, stream_book in stream.books.items():
                if token_id not in wanted_tokens or not stream_book.synchronized:
                    continue
                cached_book = self._book_cache.get(token_id)
                live_book = stream_book.clone()
                if stream_validation_ms is not None:
                    live_book.validated_at_ms = stream_validation_ms
                if cached_book is not None:
                    live_book.tick_size = cached_book.tick_size
                    live_book.min_order_size = cached_book.min_order_size
                    if (
                        cached_book.received_at_ms is not None
                        and live_book.received_at_ms is not None
                        and live_book.received_at_ms < cached_book.received_at_ms
                    ):
                        # A quiet WebSocket token can retain an old initial
                        # snapshot. Never let it overwrite a REST snapshot that
                        # was received more recently.
                        if stream_validation_ms is not None:
                            cached_book.validated_at_ms = stream_validation_ms
                        continue
                self._book_cache[token_id] = live_book
        books = {
            token_id: self._book_cache[token_id].clone()
            for token_id in wanted_tokens
            if token_id in self._book_cache
        }
        if self._race_log is not None:
            try:
                self._race_log.observe_pending_books(datetime.now(UTC), books)
            except OSError as exc:
                logger.warning("Delayed race log unavailable: %s", type(exc).__name__)
        for _, _, _, _, no_token_id, yes_token_id in prepared:
            no_book = books.get(no_token_id)
            yes_book = books.get(yes_token_id)
            if no_book is not None and yes_book is not None:
                merge_complementary_liquidity(no_book, yes_book)
        candidates: list[PaperCandidate] = []
        # Grouping observations by source scans the whole weather cache, so do
        # it once per market rather than once per outcome and contractual look-up.
        secondary_by_station: dict[tuple[str, date], tuple[StationExtrema, ...]] = {}
        for market, spec, represented, extrema, no_token_id, yes_token_id in prepared:
            station_key = ((spec.station_id or "").upper(), spec.local_date)
            if station_key not in secondary_by_station:
                secondary_by_station[station_key] = self._secondary_extrema_by_source(
                    station_key[0], spec.timezone or "UTC", spec.local_date
                )
            secondary = secondary_by_station[station_key]
            contractual = self._contractual_extrema(spec, secondary)
            if spec.routine_metar_only:
                # No other feed can tell SPECI from routine, so none may act as
                # an independent seal for this market (first-mover included).
                secondary = (contractual,) if contractual is not None else ()
            recent_history = tuple(
                item
                for item in self._recent_extremes_cache.get(station_key[0], ())
                if item[0] < spec.local_date
            )
            if no_token_id in books:
                no_book = books[no_token_id]
                candidates.append(
                    PaperCandidate(
                        market=market,
                        spec=spec,
                        represented=represented,
                        extrema=extrema,
                        token_id=no_token_id,
                        book=no_book,
                        forecast=self._candidate_forecast(station_key),
                        primary_extrema=contractual,
                        secondary_extrema=secondary,
                        outcome="No",
                        tick_size=no_book.tick_size,
                        min_order_size=no_book.min_order_size,
                        recent_daily_extremes=recent_history,
                    )
                )
            if yes_token_id in books:
                yes_book = books[yes_token_id]
                candidates.append(
                    PaperCandidate(
                        market=market,
                        spec=spec,
                        represented=represented,
                        extrema=extrema,
                        token_id=yes_token_id,
                        book=yes_book,
                        forecast=self._candidate_forecast(station_key),
                        primary_extrema=contractual,
                        secondary_extrema=secondary,
                        outcome="Yes",
                        tick_size=yes_book.tick_size,
                        min_order_size=yes_book.min_order_size,
                        recent_daily_extremes=recent_history,
                    )
                )
        self._paper_candidate_count = len(candidates)
        self._paper_forecast_station_count = len(
            {
                candidate.spec.station_id
                for candidate in candidates
                if candidate.forecast is not None
            }
        )
        if reconciled_now or not self._paper_hot_stream_tokens:
            self._paper_hot_stream_tokens = self._select_hot_stream_tokens(
                candidates,
                outcome_pairs,
                tuple(retained_stream_token_ids),
            )
        await self._ensure_market_stream(list(self._paper_hot_stream_tokens))
        persistence_batch: _PaperPersistenceBatch | None = None
        async with self._paper_lock:
            self._paper_candidates = {candidate.token_id: candidate for candidate in candidates}
            self._paper_outcome_pairs = outcome_pairs
            stream_entry_ready = self._market_stream_connected()
            entry_block = self._paper_entry_block_reason()
            pending_station_ids = set(self._paper_pending_entry_station_ids)
            evaluate_full_entries = bool(
                stream_entry_ready
                and (not self._paper_stream_was_entry_ready or self._paper_force_full_entry_sweep)
            )
            evaluate_targeted_entries = bool(
                stream_entry_ready and not evaluate_full_entries and pending_station_ids
            )
            entry_candidates = (
                candidates
                if evaluate_full_entries
                else [
                    candidate
                    for candidate in candidates
                    if (candidate.spec.station_id or "").upper() in pending_station_ids
                ]
            )
            changed, new_signals = self._paper.cycle(
                candidates,
                now,
                [trade for stream in self._market_streams for trade in stream.drain_trades()],
                allow_new_entries=stream_entry_ready and entry_block is None,
                evaluate_entries=(evaluate_full_entries or evaluate_targeted_entries),
                entry_candidates=entry_candidates,
                entry_block_reason=entry_block or "market_stream_disconnected",
            )
            self._paper_stream_was_entry_ready = stream_entry_ready
            if evaluate_full_entries:
                self._paper_last_full_entry_revision = cycle_input_revision
                if self._paper_entry_inputs_revision == cycle_input_revision:
                    self._paper_force_full_entry_sweep = False
                    self._paper_pending_entry_station_ids.clear()
                self._paper_full_entry_sweep_count += 1
            elif evaluate_targeted_entries:
                if self._paper_entry_inputs_revision == cycle_input_revision:
                    self._paper_pending_entry_station_ids.difference_update(pending_station_ids)
                self._paper_targeted_entry_sweep_count += 1
                self._paper_targeted_entry_candidate_count += len(entry_candidates)
            else:
                self._paper_maintenance_sweep_count += 1
            self._sync_paper_read_model()
            self._notify_paper_events()
            self._maybe_send_daily_summary(now)
            audited_signals = self._signal_audit.select(new_signals)
            persistence_batch = self._paper_persistence_batch(
                audited_signals,
                include_state=changed or (
                    self._paper_local_checkpoint_retry_at is not None
                    and now >= self._paper_local_checkpoint_retry_at
                ),
            )
        if persistence_batch is not None:
            await self._enqueue_persistence(persistence_batch)
        self._paper_last_cycle_ms = (perf_counter() - cycle_started) * 1000
