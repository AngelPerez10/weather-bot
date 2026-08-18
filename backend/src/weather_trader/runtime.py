from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from html import escape
from time import perf_counter
from zoneinfo import ZoneInfo

from websockets.exceptions import ConnectionClosed

from weather_trader.api.store import ReadModel
from weather_trader.config import ExecutionMode, Settings
from weather_trader.database import Database, DiscoveryRepository, PaperRepository
from weather_trader.discovery.gamma import GammaClient
from weather_trader.discovery.service import MarketDiscoveryService
from weather_trader.domain.models import (
    DiscoveredMarket,
    Observation,
    ResolutionSpec,
    StationMetadata,
)
from weather_trader.execution import (
    DryRunExecutionPolicy,
    DryRunExecutionRouter,
    DryRunOrderIntent,
    OrderSide,
    TimeInForce,
)
from weather_trader.market_data import (
    ClobMarketDataClient,
    LocalOrderBook,
    MarketWebSocketClient,
    OrderBookDesynchronizedError,
    merge_complementary_liquidity,
)
from weather_trader.notifications import TelegramNotifier
from weather_trader.paper import (
    PaperCandidate,
    PaperCheckpointStore,
    PaperClosedTrade,
    PaperOrder,
    PaperPosition,
    PaperSignal,
    PaperTradingEngine,
    SignalAuditCompactor,
    StationExtrema,
)
from weather_trader.resolution_rules import ResolutionRulesParser
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
)
from weather_trader.weather import (
    AviationWeatherProvider,
    EnsembleExtremeForecast,
    EnsembleForecastRequest,
    OpenMeteoEnsembleProvider,
)

logger = logging.getLogger(__name__)


def _telegram_text(value: object) -> str:
    """Escape dynamic market data before sending Telegram HTML."""

    return escape(str(value), quote=False)


def _position_exit_status(value: str) -> str:
    return {
        "confirming_entry": "Confirmando la entrada",
        "waiting_fresh_book": "Esperando libro fresco",
        "waiting_buyer_0.99": "Esperando comprador real a 99¢",
        "waiting_full_depth_0.99": "Falta profundidad compradora a 99¢",
        "executable_0.99": "Venta ejecutable a 99¢",
    }.get(value, "Salida publicada a 99¢")


def _short_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


@dataclass(frozen=True)
class _PaperPersistenceBatch:
    state: dict[str, object] | None
    signals: tuple[dict[str, object], ...]
    orders: tuple[dict[str, object], ...]
    positions: tuple[dict[str, object], ...]
    fills: tuple[dict[str, object], ...]


class DiscoveryRuntime:
    """Keeps the read model and PostgreSQL audit store synchronized with Gamma."""

    def __init__(self, settings: Settings, read_model: ReadModel) -> None:
        self._settings = settings
        self._read_model = read_model
        self._database = Database(settings.database_url)
        self._repository = DiscoveryRepository(self._database.sessions)
        self._paper_repository = PaperRepository(self._database.sessions)
        self._client = GammaClient(
            str(settings.gamma_base_url),
            settings.http_timeout_seconds,
            tag_slug=settings.gamma_tag_slug,
        )
        self._service = MarketDiscoveryService(
            ResolutionRulesParser(settings.allowed_resolution_hosts)
        )
        self._clob = ClobMarketDataClient(
            str(settings.clob_base_url), settings.http_timeout_seconds
        )
        self._market_stream = MarketWebSocketClient()
        self._market_streams: list[MarketWebSocketClient] = [self._market_stream]
        self._market_stream_stop: asyncio.Event | None = None
        self._market_stream_task: asyncio.Task[None] | None = None
        self._market_stream_stops: list[asyncio.Event] = []
        self._market_stream_tasks: list[asyncio.Task[None]] = []
        self._market_stream_token_shards: tuple[tuple[str, ...], ...] = ()
        self._market_stream_tokens: tuple[str, ...] = ()
        self._weather = AviationWeatherProvider()
        open_meteo_api_key = (
            settings.open_meteo_api_key.get_secret_value()
            if settings.open_meteo_api_key is not None
            else None
        )
        self._forecast = OpenMeteoEnsembleProvider(
            max_bias_celsius=settings.paper_forecast_max_bias_celsius,
            base_url=str(settings.open_meteo_ensemble_base_url),
            api_key=open_meteo_api_key,
            models=settings.open_meteo_ensemble_models,
            daily_weighted_call_budget=(
                settings.open_meteo_daily_weighted_call_budget
            ),
        )
        self._question_parser = TemperatureQuestionParser()
        self._paper = PaperTradingEngine(settings)
        self._dry_run_execution = DryRunExecutionRouter(
            DryRunExecutionPolicy(
                max_book_age_seconds=min(
                    settings.paper_entry_book_max_age_seconds,
                    settings.paper_exit_book_max_age_seconds,
                ),
                max_order_notional=settings.paper_max_order_notional,
                final_exit_price=settings.paper_exit_final,
            )
        )
        self._telegram = TelegramNotifier(
            enabled=settings.telegram_enabled,
            bot_token=(
                settings.telegram_bot_token.get_secret_value()
                if settings.telegram_bot_token is not None
                else None
            ),
            chat_id=settings.telegram_chat_id,
            api_base_url=settings.telegram_api_base_url,
            timeout_seconds=settings.telegram_timeout_seconds,
            poll_seconds=settings.telegram_poll_seconds,
            command_handler=self._handle_telegram_command,
        )
        self._telegram_notified_entry_ids: set[str] = set()
        self._telegram_notified_trade_ids: set[str] = set()
        self._dry_run_mirrored_entry_ids: set[str] = set()
        self._dry_run_mirrored_trade_ids: set[str] = set()
        self._telegram_summary_dates: set[date] = set()
        self._weather_cache: dict[tuple[str, datetime], Observation] = {}
        self._weather_refreshed_at: datetime | None = None
        self._forecast_cache: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        self._forecast_refreshed_at: datetime | None = None
        self._forecast_attempted_station_ids: set[tuple[str, date]] = set()
        self._station_metadata_cache: dict[str, StationMetadata] = {}
        self._book_cache: dict[str, LocalOrderBook] = {}
        self._book_reconciled_at: datetime | None = None
        self._refresh_lock = asyncio.Lock()
        self._paper_lock = asyncio.Lock()
        self._paper_data_lock = asyncio.Lock()
        self._paper_checkpoint = PaperCheckpointStore(settings.paper_checkpoint_path)
        self._paper_checkpoint_lock = asyncio.Lock()
        self._paper_persistence_queue: asyncio.Queue[_PaperPersistenceBatch] = (
            asyncio.Queue(maxsize=settings.paper_persistence_queue_max_batches)
        )
        self._paper_persistence_dropped_batches = 0
        self._paper_persistence_task: asyncio.Task[None] | None = None
        self._signal_audit = SignalAuditCompactor(
            timedelta(seconds=settings.paper_signal_audit_heartbeat_seconds)
        )
        self._paper_persistence_error: str | None = None
        self._paper_last_persisted_at: datetime | None = None
        self._paper_last_persistence_ms: float | None = None
        self._paper_last_persisted_signals = 0
        self._paper_signal_events_pruned_at: datetime | None = None
        self._paper_last_cycle_ms: float | None = None
        self._paper_last_reaction_latency_ms: float | None = None
        self._paper_last_market_update_at: datetime | None = None
        self._paper_market_update_count = 0
        self._paper_weather_refresh_error: str | None = None
        self._paper_forecast_refresh_error: str | None = None
        self._paper_forecast_refresh_ms: float | None = None
        self._paper_discovered_market_count = 0
        self._paper_prepared_market_count = 0
        self._paper_candidate_count = 0
        self._paper_station_count = 0
        self._paper_weather_station_count = 0
        self._paper_forecast_station_count = 0
        self._paper_candidates: dict[str, PaperCandidate] = {}
        self._paper_outcome_pairs: dict[str, tuple[str, str]] = {}
        self._paper_hot_stream_tokens: tuple[str, ...] = ()
        self._tasks: list[asyncio.Task[None]] = []
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None

    async def start(self) -> None:
        if self._tasks:
            return
        if self._settings.execution_mode is ExecutionMode.PAPER:
            await self._restore_paper()
            self._telegram_notified_entry_ids = {
                f"entry-{order.order_id}"
                for order in self._paper.orders.values()
                if order.original_shares > order.remaining_shares
            }
            self._telegram_notified_trade_ids = {
                trade.trade_id for trade in self._paper.closed_trades
            }
            # Dry-run metrics describe intents observed during this process,
            # not historical records restored from PostgreSQL.
            self._dry_run_mirrored_entry_ids = set(self._telegram_notified_entry_ids)
            self._dry_run_mirrored_trade_ids = set(self._telegram_notified_trade_ids)
            self._sync_paper_read_model()
            self._paper_persistence_task = asyncio.create_task(
                self._run_paper_persistence(),
                name="weather-paper-persistence",
            )
        self._tasks.append(
            asyncio.create_task(self._run(), name="weather-market-discovery")
        )
        if self._settings.execution_mode is ExecutionMode.PAPER:
            self._tasks.append(
                asyncio.create_task(
                    self._run_paper_data(), name="weather-paper-data-preloader"
                )
            )
            self._tasks.append(
                asyncio.create_task(self._run_paper(), name="weather-paper-shadow")
            )
            self._tasks.append(
                asyncio.create_task(
                    self._run_paper_market_reactor(),
                    name="weather-paper-market-reactor",
                )
            )
        await self._telegram.start()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        for stop in self._market_stream_stops:
            stop.set()
        for task in self._market_stream_tasks:
            task.cancel()
        for task in self._market_stream_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._market_stream_tasks.clear()
        self._market_stream_stops.clear()
        self._market_stream_task = None
        self._market_stream_stop = None
        if self._paper_persistence_task is not None:
            try:
                await asyncio.wait_for(self._paper_persistence_queue.join(), timeout=10)
            except TimeoutError:
                logger.warning(
                    "Paper persistence shutdown timed out with %d queued batches",
                    self._paper_persistence_queue.qsize(),
                )
            self._paper_persistence_task.cancel()
            try:
                await self._paper_persistence_task
            except asyncio.CancelledError:
                pass
            self._paper_persistence_task = None
        await self._telegram.stop()
        await self._client.aclose()
        await self._clob.aclose()
        await self._weather.aclose()
        await self._forecast.aclose()
        await self._database.close()

    async def refresh(self) -> int:
        async with self._refresh_lock:
            events = [event async for event in self._client.iter_active_events()]
            rows = self._service.parse_events(events)
            # Discovery must keep trading from the fresh Gamma snapshot even
            # when the audit database is unavailable.
            self._read_model.replace(rows)
            self.last_success_at = datetime.now(UTC)
            try:
                await self._repository.upsert(rows)
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.warning(
                    "Discovery refreshed %d markets in memory; database unavailable: %s",
                    len(rows),
                    type(exc).__name__,
                )
            else:
                self.last_error = None
                logger.info(
                    "Discovery refresh persisted %d temperature markets", len(rows)
                )
            return len(rows)

    async def _run(self) -> None:
        while True:
            try:
                await self.refresh()
            # The daemon must retain the last valid snapshot across transient provider/DB errors.
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.exception("Discovery refresh failed")
            await asyncio.sleep(self._settings.discovery_interval_seconds)

    async def _run_paper(self) -> None:
        while True:
            try:
                if not self._read_model.markets:
                    await self.refresh()
                await self.paper_cycle()
            except Exception as exc:
                self._paper.last_error = type(exc).__name__
                logger.exception("Paper/shadow cycle failed")
                self._sync_paper_read_model()
            await asyncio.sleep(self._settings.paper_cycle_seconds)

    async def _run_paper_data(self) -> None:
        """Preload observations and ensembles outside the execution hot path."""

        while True:
            try:
                if self._read_model.markets:
                    async with self._paper_data_lock:
                        now = datetime.now(UTC)
                        if (
                            self._weather_refreshed_at is None
                            or now - self._weather_refreshed_at
                            >= timedelta(
                                seconds=self._settings.paper_weather_refresh_seconds
                            )
                        ):
                            await self._refresh_weather(now)
                        active_station_dates = set(self._active_forecast_stations(now))
                        self._forecast_attempted_station_ids.intersection_update(
                            active_station_dates
                        )
                        requestable = self._requestable_forecast_station_ids(now)
                        forecast_due = (
                            self._forecast_refreshed_at is None
                            or now - self._forecast_refreshed_at
                            >= timedelta(
                                seconds=self._settings.paper_forecast_refresh_seconds
                            )
                        )
                        if forecast_due or not requestable.issubset(
                            self._forecast_attempted_station_ids
                        ):
                            await self._refresh_forecasts(now)
            except Exception as exc:
                # Cached data remains usable within its normal freshness limits.
                # Provider latency or failure must never freeze book processing.
                self._paper_forecast_refresh_error = type(exc).__name__
                logger.exception("Paper weather/forecast preload failed")
            await asyncio.sleep(self._settings.paper_data_loop_seconds)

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
                asyncio.create_task(
                    stream.wait_for_update(versions[stream], timeout=1.0)
                ): stream
                for stream in streams
            }
            done, pending = await asyncio.wait(
                waiters, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                stream = waiters[task]
                versions[stream] = task.result()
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
                candidates, books = self._stream_update_candidates(
                    stream, updated_token_ids
                )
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
                    changed, signals = self._paper.market_update(
                        candidates,
                        books,
                        reaction_at,
                        stream.drain_trades(),
                    )
                    # Order-book telemetry is useful even when no cash/share
                    # state changed; keep the API view current on every event.
                    self._sync_paper_read_model()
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
            1
            for spec in self._read_model.specs.values()
            if self._is_market_local_today(spec, now)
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
            extrema = self._extrema(spec.station_id, spec.timezone, spec.local_date)
            no_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "no"),
                None,
            )
            yes_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "yes"),
                None,
            )
            if (
                represented is None
                or extrema is None
                or no_outcome is None
                or yes_outcome is None
            ):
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
        self._paper_weather_station_count = len(
            {item[3].station_id for item in prepared}
        )
        retained_token_ids = [
            position.token_id for position in self._paper.positions.values()
        ] + [
            order.token_id
            for order in self._paper.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
        ]
        retained_stream_token_ids = set(retained_token_ids)
        for token_id in tuple(retained_token_ids):
            pair = outcome_pairs.get(token_id)
            retained_stream_token_ids.update(pair or ())
        token_ids.extend(
            position.token_id for position in self._paper.positions.values()
        )
        token_ids.extend(
            order.token_id
            for order in self._paper.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
        )
        reconcile_due = (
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
                logger.warning(
                    "CLOB REST reconciliation failed; retaining fresh stream cache"
                )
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
        for stream in self._market_streams:
            for token_id, stream_book in stream.books.items():
                if token_id not in token_ids or not stream_book.synchronized:
                    continue
                cached_book = self._book_cache.get(token_id)
                live_book = stream_book.clone()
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
                        continue
                self._book_cache[token_id] = live_book
        books = {
            token_id: self._book_cache[token_id].clone()
            for token_id in set(token_ids)
            if token_id in self._book_cache
        }
        for _, _, _, _, no_token_id, yes_token_id in prepared:
            no_book = books.get(no_token_id)
            yes_book = books.get(yes_token_id)
            if no_book is not None and yes_book is not None:
                merge_complementary_liquidity(no_book, yes_book)
        candidates: list[PaperCandidate] = []
        for market, spec, represented, extrema, no_token_id, yes_token_id in prepared:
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
                        forecast=self._forecast_cache.get(
                            ((spec.station_id or "").upper(), spec.local_date)
                        ),
                        outcome="No",
                        tick_size=no_book.tick_size,
                        min_order_size=no_book.min_order_size,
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
                        forecast=self._forecast_cache.get(
                            ((spec.station_id or "").upper(), spec.local_date)
                        ),
                        outcome="Yes",
                        tick_size=yes_book.tick_size,
                        min_order_size=yes_book.min_order_size,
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
            self._paper_candidates = {
                candidate.token_id: candidate for candidate in candidates
            }
            self._paper_outcome_pairs = outcome_pairs
            changed, new_signals = self._paper.cycle(
                candidates,
                now,
                [
                    trade
                    for stream in self._market_streams
                    for trade in stream.drain_trades()
                ],
            )
            self._sync_paper_read_model()
            self._notify_paper_events()
            self._maybe_send_daily_summary(now)
            audited_signals = self._signal_audit.select(new_signals)
            persistence_batch = self._paper_persistence_batch(
                audited_signals,
                include_state=changed,
            )
        if persistence_batch is not None:
            await self._enqueue_persistence(persistence_batch)
        self._paper_last_cycle_ms = (perf_counter() - cycle_started) * 1000

    def _outcome_pairs(self) -> dict[str, tuple[str, str]]:
        pairs: dict[str, tuple[str, str]] = {}
        for market in self._read_model.markets.values():
            no_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "no"),
                None,
            )
            yes_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "yes"),
                None,
            )
            if no_outcome is None or yes_outcome is None:
                continue
            pair = (no_outcome.token_id, yes_outcome.token_id)
            pairs[no_outcome.token_id] = pair
            pairs[yes_outcome.token_id] = pair
        return pairs

    def _stream_update_candidates(
        self,
        stream: MarketWebSocketClient,
        updated_token_ids: set[str],
    ) -> tuple[list[PaperCandidate], dict[str, LocalOrderBook]]:
        relevant_token_ids: set[str] = set()
        pairs: set[tuple[str, str]] = set()
        for token_id in updated_token_ids:
            pair = self._paper_outcome_pairs.get(token_id)
            if pair is None:
                relevant_token_ids.add(token_id)
                continue
            pairs.add(pair)
            relevant_token_ids.update(pair)
        books: dict[str, LocalOrderBook] = {}
        for token_id in relevant_token_ids:
            cached_book = self._book_cache.get(token_id)
            stream_book = stream.books.get(token_id)
            stream_is_current = bool(
                stream_book is not None
                and stream_book.synchronized
                and not (
                    cached_book is not None
                    and cached_book.received_at_ms is not None
                    and stream_book.received_at_ms is not None
                    and stream_book.received_at_ms < cached_book.received_at_ms
                )
            )
            if not stream_is_current:
                if cached_book is not None and cached_book.synchronized:
                    books[token_id] = cached_book.clone()
                continue
            assert stream_book is not None
            raw_book = stream_book.clone()
            if cached_book is not None:
                raw_book.tick_size = cached_book.tick_size
                raw_book.min_order_size = cached_book.min_order_size
            self._book_cache[token_id] = raw_book
            books[token_id] = raw_book.clone()
        for no_token_id, yes_token_id in pairs:
            no_book = books.get(no_token_id)
            yes_book = books.get(yes_token_id)
            if no_book is not None and yes_book is not None:
                merge_complementary_liquidity(no_book, yes_book)
        candidates = [
            replace(candidate, book=books[token_id])
            for token_id, candidate in self._paper_candidates.items()
            if token_id in books
        ]
        return candidates, books

    async def _ensure_market_stream(self, token_ids: list[str]) -> None:
        normalized = tuple(sorted(set(token_ids)))
        if not normalized:
            return
        shard_size = self._settings.paper_market_stream_max_tokens
        shards = tuple(
            normalized[index : index + shard_size]
            for index in range(0, len(normalized), shard_size)
        )
        if (
            shards == self._market_stream_token_shards
            and self._market_stream_tasks
            and all(not task.done() for task in self._market_stream_tasks)
        ):
            return
        for stop in self._market_stream_stops:
            stop.set()
        for task in self._market_stream_tasks:
            task.cancel()
        for task in self._market_stream_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except (ConnectionClosed, OrderBookDesynchronizedError) as exc:
                logger.warning(
                    "Restarting failed market stream: %s", type(exc).__name__
                )
        self._market_streams = [MarketWebSocketClient() for _ in shards]
        self._market_stream_stops = [asyncio.Event() for _ in shards]
        self._market_stream_tasks = [
            asyncio.create_task(
                stream.run(list(shard), stop),
                name=f"weather-clob-market-stream-{index}",
            )
            for index, (stream, shard, stop) in enumerate(
                zip(self._market_streams, shards, self._market_stream_stops),
                start=1,
            )
        ]
        self._market_stream = self._market_streams[0]
        self._market_stream_stop = self._market_stream_stops[0]
        self._market_stream_task = self._market_stream_tasks[0]
        self._market_stream_token_shards = shards
        self._market_stream_tokens = normalized

    def _select_hot_stream_tokens(
        self,
        candidates: Sequence[PaperCandidate],
        outcome_pairs: dict[str, tuple[str, str]],
        retained_token_ids: Sequence[str],
    ) -> tuple[str, ...]:
        """Cover the full universe, ranking only if the shard budget is exceeded."""

        maximum_tokens = (
            self._settings.paper_market_stream_max_tokens
            * self._settings.paper_market_stream_max_connections
        )
        complete_universe = set(retained_token_ids) | {
            candidate.token_id for candidate in candidates
        }
        if len(complete_universe) <= maximum_tokens:
            return tuple(sorted(complete_universe))

        ranked_markets: dict[str, tuple[Decimal, Decimal, Decimal, tuple[str, ...]]] = (
            {}
        )
        for candidate in candidates:
            ask = candidate.book.best_ask
            if ask is None:
                continue
            forecast_yes = self._paper._forecast_probability_yes(candidate)
            if forecast_yes is None:
                confidence = Decimal(0)
            elif candidate.outcome == "Yes":
                confidence = forecast_yes
            else:
                confidence = Decimal(1) - forecast_yes
            if self._settings.paper_reference_entry_floor <= ask <= Decimal("0.98"):
                price_tier = Decimal(3)
            elif ask == Decimal("0.99"):
                price_tier = Decimal(2)
            elif Decimal("0.60") <= ask < Decimal(1):
                price_tier = Decimal(1)
            else:
                price_tier = Decimal(0)
            pair = outcome_pairs.get(candidate.token_id) or (candidate.token_id,)
            # Actionable books keep both outcomes for synthetic liquidity. For
            # pre-entry 1.00 books, watch the high-confidence token itself so a
            # sudden 0.97 ask can be detected without spending two stream slots.
            watch_tokens = pair if price_tier > 0 else (candidate.token_id,)
            score = (
                price_tier,
                confidence,
                -abs(ask - self._settings.paper_reference_target_entry),
                watch_tokens,
            )
            previous = ranked_markets.get(candidate.market.market_id)
            if previous is None or score[:3] > previous[:3]:
                ranked_markets[candidate.market.market_id] = score

        selected = set(retained_token_ids)
        for _, _, _, pair in sorted(
            ranked_markets.values(), key=lambda item: item[:3], reverse=True
        ):
            if (
                len(selected | set(pair))
                > maximum_tokens
            ):
                continue
            selected.update(pair)
        return tuple(sorted(selected))

    async def _refresh_weather(self, now: datetime) -> None:
        station_ids = sorted(
            {
                spec.station_id
                for spec in self._read_model.specs.values()
                if self._is_market_local_today(spec, now)
                and spec.station_id
                and len(spec.station_id) == 4
                and spec.station_id.isalpha()
                and spec.station_id not in {"NOAA", "METAR"}
            }
        )
        try:
            observations = await self._weather.observations_for_stations(
                station_ids, hours=48
            )
        except Exception as exc:
            # Keep the last valid observation and let the ensemble continue to
            # work. A transient NOAA outage must not skip the complete paper
            # cycle or stop market-book processing.
            logger.warning("Weather refresh unavailable: %s", type(exc).__name__)
            self._paper_weather_refresh_error = type(exc).__name__
            observations = []
        else:
            self._paper_weather_refresh_error = None
        for observation in observations:
            key = (observation.station_id, observation.observed_at)
            if key not in self._weather_cache:
                self._weather_cache[key] = observation
        cutoff = now - timedelta(hours=54)
        self._weather_cache = {
            key: value
            for key, value in self._weather_cache.items()
            if value.observed_at >= cutoff
        }
        self._weather_refreshed_at = now
        self._paper.last_weather_at = now

    async def _refresh_forecasts(self, now: datetime) -> None:
        refresh_started = perf_counter()
        stations = self._active_forecast_stations(now)
        requestable = {
            station_date
            for station_date, timezone in stations.items()
            if (extrema := self._extrema(station_date[0], timezone, station_date[1]))
            is not None
            and extrema.latest_temperature_celsius is not None
        }
        self._forecast_attempted_station_ids.update(requestable)
        missing_metadata = sorted(
            {station_id for station_id, _ in requestable}
            - self._station_metadata_cache.keys()
        )
        if missing_metadata:
            try:
                self._station_metadata_cache.update(
                    await self._weather.station_metadata_for_stations(missing_metadata)
                )
            except Exception as exc:
                logger.warning(
                    "Station metadata batch unavailable for %d stations: %s",
                    len(missing_metadata),
                    type(exc).__name__,
                )

        requests: list[EnsembleForecastRequest] = []
        for (station_id, target_date), timezone in sorted(stations.items()):
            extrema = self._extrema(station_id, timezone, target_date)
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

        # Five-location batches keep response sizes bounded. The provider parses
        # every coordinate independently, so one bad station no longer triggers
        # paid re-downloads of the valid locations in its batch.
        forecasts = await self._forecast.forecast_extremes_resilient(
            requests,
            batch_size=5,
            max_concurrency=2,
        )
        self._forecast_cache.update(
            {
                (forecast.station_id.upper(), forecast.local_date): forecast
                for forecast in forecasts.values()
            }
        )
        successes = len(forecasts)
        active_keys = set(stations)
        self._forecast_cache = {
            station_date: forecast
            for station_date, forecast in self._forecast_cache.items()
            if station_date in active_keys
        }
        self._forecast_refreshed_at = now
        self._paper_forecast_refresh_error = (
            self._forecast.last_error if requests and not forecasts else None
        )
        self._paper_forecast_refresh_ms = (perf_counter() - refresh_started) * 1000
        logger.info(
            "Ensemble refresh prepared %d/%d stations", successes, len(stations)
        )

    def _requestable_forecast_station_ids(self, now: datetime) -> set[tuple[str, date]]:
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
                    spec.station_id, spec.timezone, spec.local_date
                )
            )
            is not None
            and extrema.latest_temperature_celsius is not None
        }

    def _active_forecast_stations(self, now: datetime) -> dict[tuple[str, date], str]:
        return {
            (spec.station_id.upper(), spec.local_date): spec.timezone
            for spec in self._read_model.specs.values()
            if self._is_market_local_today(spec, now)
            and spec.local_date
            and spec.station_id
            and spec.timezone
            and len(spec.station_id) == 4
            and spec.station_id.isalpha()
            and spec.station_id not in {"NOAA", "METAR"}
        }

    @staticmethod
    def _is_market_local_today(spec: ResolutionSpec, now: datetime) -> bool:
        if spec.local_date is None or not spec.timezone:
            return False
        try:
            local_date = now.astimezone(ZoneInfo(spec.timezone)).date()
        except (KeyError, ValueError):
            return False
        return spec.local_date == local_date

    def _extrema(
        self, station_id: str, timezone: str, target_date: date
    ) -> StationExtrema | None:
        timezone_info = ZoneInfo(timezone)
        rows = [
            item
            for (cached_station, _), item in self._weather_cache.items()
            if cached_station == station_id
            and item.observed_at.astimezone(timezone_info).date() == target_date
        ]
        if not rows:
            return None
        latest = max(rows, key=lambda item: item.observed_at)
        return StationExtrema(
            station_id=station_id,
            local_date=rows[0].observed_at.astimezone(timezone_info).date(),
            maximum_celsius=max(item.temperature_celsius for item in rows),
            minimum_celsius=min(item.temperature_celsius for item in rows),
            latest_temperature_celsius=latest.temperature_celsius,
            latest_received_at=max(item.received_at for item in rows),
        )

    async def _restore_paper(self) -> None:
        payload: dict[str, object] | None = None
        try:
            payload = await self._paper_checkpoint.load()
        except (OSError, TypeError, ValueError):
            logger.exception("Local paper checkpoint is invalid")
        if payload is None:
            try:
                payload = await self._paper_repository.load()
            except Exception as exc:
                self._paper_persistence_error = type(exc).__name__
                logger.warning(
                    "Paper database restore unavailable; using configured bankroll: %s",
                    type(exc).__name__,
                )
        if not payload:
            return
        try:
            raw_orders = payload.get("orders", [])
            raw_positions = payload.get("positions", [])
            raw_closed = payload.get("closed_trades", [])
            if (
                not isinstance(raw_orders, list)
                or not isinstance(raw_positions, list)
                or not isinstance(raw_closed, list)
            ):
                raise TypeError("Paper aggregate collections must be lists")
            self._paper.restore(
                cash=Decimal(str(payload["cash"])),
                realized_pnl=Decimal(str(payload["realized_pnl"])),
                high_water_realized_profit=Decimal(
                    str(payload["high_water_realized_profit"])
                ),
                wins=int(str(payload["wins"])),
                losses=int(str(payload["losses"])),
                fills_today=int(str(payload.get("fills_today", 0))),
                orders=[PaperOrder.model_validate(item) for item in raw_orders],
                positions=[
                    PaperPosition.model_validate(item) for item in raw_positions
                ],
                closed_trades=[
                    PaperClosedTrade.model_validate(item) for item in raw_closed
                ],
            )
        except (KeyError, TypeError, ValueError):
            logger.exception(
                "Stored paper state is invalid; starting with configured bankroll"
            )

    def _paper_persistence_batch(
        self,
        new_signals: Sequence[PaperSignal],
        *,
        include_state: bool,
    ) -> _PaperPersistenceBatch | None:
        if not include_state and not new_signals:
            return None
        orders = list(self._paper.orders.values()) if include_state else []
        positions = list(self._paper.positions.values()) if include_state else []
        closed = self._paper.closed_trades if include_state else []
        state: dict[str, object] | None = None
        if include_state:
            account = self._paper.account()
            state = {
                "cash": str(self._paper.cash),
                "realized_pnl": str(self._paper.realized_pnl),
                "high_water_realized_profit": str(
                    self._paper.high_water_realized_profit
                ),
                "wins": self._paper.wins,
                "losses": self._paper.losses,
                "fills_today": self._paper.fills_today,
                "account": account.model_dump(mode="json"),
                "orders": [item.model_dump(mode="json") for item in orders],
                "positions": [item.model_dump(mode="json") for item in positions],
                "closed_trades": [
                    item.model_dump(mode="json") for item in closed[-1000:]
                ],
            }
        entry_fills: list[dict[str, object]] = [
            {
                "id": f"entry-{item.order_id}",
                "payload": {
                    "order_id": item.order_id,
                    "market_id": item.market_id,
                    "token_id": item.token_id,
                    "side": item.side,
                    "price": str(item.limit_price),
                    "filled_shares": str(item.original_shares - item.remaining_shares),
                    "paper": True,
                },
            }
            for item in orders
            if item.original_shares > item.remaining_shares
        ]
        exit_fills: list[dict[str, object]] = [
            {"id": item.trade_id, "payload": item.model_dump(mode="json")}
            for item in closed[-1000:]
        ]
        latest_signal_records = tuple(
            {
                "id": f"paper-latest-{item.token_id}",
                "payload": item.model_dump(mode="json"),
            }
            for item in new_signals
        )
        actionable_floor = min(
            self._settings.paper_reference_entry_floor,
            self._settings.paper_ensemble_entry_floor,
            self._settings.paper_monotonic_entry_floor,
        )
        actionable_signal_events = tuple(
            {
                "id": f"paper-event-{item.signal_id}",
                "payload": {
                    **item.model_dump(mode="json"),
                    "audit_kind": "actionable_transition",
                },
            }
            for item in new_signals
            if self._settings.paper_store_actionable_signal_events
            and (
                item.allowed
                or actionable_floor
                <= item.ask_price
                <= self._settings.paper_max_entry_price
            )
        )
        return _PaperPersistenceBatch(
            state=state,
            # Latest-state rows remain bounded. Only actionable price-band
            # transitions receive immutable IDs, and those are pruned after the
            # configured short retention window.
            signals=(*latest_signal_records, *actionable_signal_events),
            orders=tuple(
                {"id": item.order_id, "payload": item.model_dump(mode="json")}
                for item in orders
            ),
            positions=tuple(
                {"id": item.position_id, "payload": item.model_dump(mode="json")}
                for item in positions
            ),
            fills=(*entry_fills, *exit_fills),
        )

    async def _enqueue_persistence(self, batch: _PaperPersistenceBatch) -> None:
        # The portfolio aggregate is tiny and is the only state needed for a
        # safe restart. Persist it locally before treating PostgreSQL as a
        # best-effort audit destination.
        if batch.state is not None:
            checkpoint = {
                **batch.state,
                "checkpointed_at": datetime.now(UTC).isoformat(),
            }
            try:
                async with self._paper_checkpoint_lock:
                    await self._paper_checkpoint.save(checkpoint)
            except OSError:
                logger.exception("Local paper checkpoint write failed")
        while self._paper_persistence_queue.full():
            try:
                self._paper_persistence_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._paper_persistence_queue.task_done()
            self._paper_persistence_dropped_batches += 1
        self._paper_persistence_queue.put_nowait(batch)

    async def _run_paper_persistence(self) -> None:
        while True:
            batches = [await self._paper_persistence_queue.get()]
            while len(batches) < 32:
                try:
                    batches.append(self._paper_persistence_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            batch = self._merge_persistence_batches(batches)
            retry_delay = 0.25
            while True:
                started = perf_counter()
                try:
                    await self._paper_repository.save(
                        state=batch.state,
                        signals=list(batch.signals),
                        orders=list(batch.orders),
                        positions=list(batch.positions),
                        fills=list(batch.fills),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._paper_persistence_error = type(exc).__name__
                    logger.warning(
                        "Paper persistence unavailable; retrying in %.2fs: %s",
                        retry_delay,
                        type(exc).__name__,
                    )
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 60.0)
                    continue
                self._paper_persistence_error = None
                persisted_at = datetime.now(UTC)
                self._paper_last_persisted_at = persisted_at
                self._paper_last_persistence_ms = (perf_counter() - started) * 1000
                self._paper_last_persisted_signals = len(batch.signals)
                last_pruned_at = getattr(self, "_paper_signal_events_pruned_at", None)
                prune_due = (
                    last_pruned_at is None
                    or persisted_at - last_pruned_at >= timedelta(hours=1)
                )
                prune = getattr(self._paper_repository, "prune_paper_history", None)
                if prune_due and prune is not None:
                    try:
                        await prune(
                            before=persisted_at
                            - timedelta(
                                hours=self._settings.paper_audit_retention_hours
                            ),
                            keep_order_ids={
                                item.order_id
                                for item in self._paper.orders.values()
                                if item.status in {"OPEN", "PARTIAL"}
                            },
                            keep_position_ids={
                                item.position_id
                                for item in self._paper.positions.values()
                            },
                            keep_fill_ids={
                                item.trade_id for item in self._paper.closed_trades[-1000:]
                            },
                        )
                    except Exception as exc:
                        logger.warning(
                            "Paper signal event pruning unavailable: %s",
                            type(exc).__name__,
                        )
                    else:
                        self._paper_signal_events_pruned_at = persisted_at
                elif prune_due:
                    # Compatibility with lightweight repository doubles and old
                    # deployments during a rolling upgrade.
                    prune_events = getattr(
                        self._paper_repository, "prune_signal_events", None
                    )
                    if prune_events is not None:
                        try:
                            await prune_events(
                                before=persisted_at
                                - timedelta(
                                    hours=self._settings.paper_audit_retention_hours
                                )
                            )
                        except Exception as exc:
                            logger.warning(
                                "Paper signal event pruning unavailable: %s",
                                type(exc).__name__,
                            )
                        else:
                            self._paper_signal_events_pruned_at = persisted_at
                for _ in batches:
                    self._paper_persistence_queue.task_done()
                break

    @staticmethod
    def _merge_persistence_batches(
        batches: Sequence[_PaperPersistenceBatch],
    ) -> _PaperPersistenceBatch:
        state = next(
            (batch.state for batch in reversed(batches) if batch.state is not None),
            None,
        )

        def merged_records(attribute: str) -> tuple[dict[str, object], ...]:
            records: dict[str, dict[str, object]] = {}
            for batch in batches:
                values = getattr(batch, attribute)
                if not isinstance(values, tuple):
                    raise TypeError("Paper persistence batch records must be tuples")
                for value in values:
                    records[str(value["id"])] = value
            return tuple(records.values())

        return _PaperPersistenceBatch(
            state=state,
            signals=merged_records("signals"),
            orders=merged_records("orders"),
            positions=merged_records("positions"),
            fills=merged_records("fills"),
        )

    def _sync_paper_read_model(self) -> None:
        self._read_model.paper_account = self._paper.account()
        self._read_model.paper_orders = sorted(
            self._paper.orders.values(),
            key=lambda item: item.submitted_at,
            reverse=True,
        )
        self._read_model.paper_positions = sorted(
            self._paper.positions.values(),
            key=lambda item: item.opened_at,
            reverse=True,
        )
        self._read_model.paper_trades = sorted(
            self._paper.closed_trades, key=lambda item: item.closed_at, reverse=True
        )
        latest_signals: dict[str, PaperSignal] = {}
        for signal in self._paper.signals:
            latest_signals[signal.token_id] = signal
        self._read_model.paper_signals = sorted(
            latest_signals.values(),
            key=lambda item: item.generated_at,
            reverse=True,
        )

    def _notify_paper_events(self) -> None:
        """Queue newly observed paper fills and exits without delaying trading."""

        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        for order in self._paper.orders.values():
            filled_shares = order.original_shares - order.remaining_shares
            event_id = f"entry-{order.order_id}"
            if (
                order.purpose == "ENTRY"
                and filled_shares > 0
                and event_id not in self._dry_run_mirrored_entry_ids
            ):
                self._dry_run_mirrored_entry_ids.add(event_id)
                self._mirror_dry_run_entry(order, filled_shares, event_id)
            if (
                order.purpose == "ENTRY"
                and filled_shares > 0
                and event_id not in self._telegram_notified_entry_ids
            ):
                self._telegram_notified_entry_ids.add(event_id)
                cost = filled_shares * order.limit_price
                local_time = order.submitted_at.astimezone(timezone)
                position = self._paper.positions.get(order.market_id)
                exit_price = (
                    position.exit_order_price if position is not None else Decimal("0.99")
                )
                queue_ahead = (
                    position.exit_queue_ahead_shares
                    if position is not None
                    else Decimal(0)
                )
                self._telegram.notify(
                    "\n".join(
                        (
                            "<b>🟢💸 ENTRADA EJECUTADA · PAPER</b>",
                            "<code>🧪 SHADOW MODE</code>",
                            "────────────────────",
                            f"🌎 <b>{_telegram_text(order.city)}</b>  ·  🎲 {order.outcome}",
                            f"📜 <i>{_telegram_text(order.title)}</i>",
                            "",
                            f"📦 <b>Acciones</b>  <code>{filled_shares:.2f}</code>",
                            f"🏷️ <b>Precio</b>  <code>{order.limit_price:.2f}</code>",
                            f"💳 <b>Notional</b>  <code>${cost:.2f}</code>",
                            f"🎯 <b>Confianza</b>  <code>{order.model_probability:.3f}</code>",
                            f"📤 <b>Salida publicada</b>  <code>{exit_price:.2f}</code>",
                            f"🚦 <b>Cola inicial</b>  <code>{queue_ahead:.2f}</code> acciones",
                            f"🕒 <b>Hora</b>  {local_time:%d/%m/%Y %H:%M} CDMX",
                            "",
                            "🔔 <i>Entrada registrada correctamente</i>",
                            "⚠️ <i>Simulación: no se mueve dinero real.</i>",
                        )
                    )
                )
        for trade in self._paper.closed_trades:
            if trade.trade_id not in self._dry_run_mirrored_trade_ids:
                self._dry_run_mirrored_trade_ids.add(trade.trade_id)
                self._mirror_dry_run_exit(trade)
            if trade.trade_id in self._telegram_notified_trade_ids:
                continue
            self._telegram_notified_trade_ids.add(trade.trade_id)
            pnl_sign = "+" if trade.pnl >= 0 else ""
            header = "🔴 PÉRDIDA · PAPER" if trade.pnl < 0 else "🔵 VENTA · PAPER"
            local_time = trade.closed_at.astimezone(timezone)
            invested = trade.entry_average * trade.shares
            return_pct = (trade.pnl / invested * 100) if invested > 0 else Decimal(0)
            return_sign = "+" if return_pct >= 0 else ""
            self._telegram.notify(
                "\n".join(
                    (
                        f"<b>{header}</b>",
                        "<code>📤 POSITION CLOSED · SHADOW</code>",
                        "────────────────────",
                        f"🌎 <b>{_telegram_text(trade.city)}</b>  ·  🎲 {trade.outcome}",
                        f"📜 <i>{_telegram_text(trade.title)}</i>",
                        "",
                        f"📦 <b>Acciones</b>  <code>{trade.shares:.2f}</code>",
                        f"📥 <b>Entrada</b>  <code>{trade.entry_average:.3f}</code>",
                        f"📤 <b>Salida</b>  <code>{trade.exit_price:.2f}</code>",
                        f"💰 <b>P&amp;L</b>  <code>{pnl_sign}${trade.pnl:.2f}</code>  <i>({return_sign}{return_pct:.2f}%)</i>",
                        f"💸 <b>Comisiones</b>  <code>${trade.entry_fee + trade.exit_fee:.2f}</code>",
                        f"⏱️ <b>Duración</b>  <code>{trade.hold_seconds:.1f}s</code>",
                        f"🕒 <b>Hora</b>  {local_time:%d/%m/%Y %H:%M} CDMX",
                        f"🔎 <b>Motivo</b>  {_telegram_text(trade.reason)}",
                        "",
                        (
                            "✅ <i>Posición cerrada y saldo actualizado</i>"
                            if trade.pnl >= 0
                            else "🛑 <i>Se registró una pérdida; saldo actualizado</i>"
                        ),
                        "⚠️ <i>Simulación: no se mueve dinero real.</i>",
                    )
                )
            )

    @staticmethod
    def _book_received_at(book: LocalOrderBook | None) -> datetime | None:
        if book is None:
            return None
        timestamp_ms = book.received_at_ms or book.timestamp_ms
        if timestamp_ms is None:
            return None
        return datetime.fromtimestamp(timestamp_ms / 1000, UTC)

    def _market_stream_connected(self) -> bool:
        return bool(self._market_streams) and all(
            stream.connected for stream in self._market_streams
        )

    def _mirror_dry_run_entry(
        self, order: PaperOrder, filled_shares: Decimal, event_id: str
    ) -> None:
        book = self._book_cache.get(order.token_id)
        immediate = bool(
            order.aggressive_after is not None
            and order.aggressive_after <= order.submitted_at
        )
        time_in_force = TimeInForce.FOK if immediate else TimeInForce.GTC
        available_depth = (
            book.ask_depth_between(order.minimum_entry_price, order.max_entry_price)
            if book is not None
            else Decimal(0)
        )
        result = self._dry_run_execution.submit(
            DryRunOrderIntent(
                client_order_id=event_id,
                market_id=order.market_id,
                token_id=order.token_id,
                side=OrderSide.BUY,
                time_in_force=time_in_force,
                price=order.limit_price,
                shares=filled_shares,
                created_at=order.submitted_at,
                book_received_at=self._book_received_at(book),
                available_depth=available_depth,
                expires_at=None,
            ),
            market_stream_connected=self._market_stream_connected(),
        )
        if not result.accepted:
            logger.info(
                "Dry-run live entry rejected client_order_id=%s reasons=%s",
                event_id,
                ",".join(result.reasons),
            )

    def _mirror_dry_run_exit(self, trade: PaperClosedTrade) -> None:
        book = self._book_cache.get(
            next(
                (
                    position.token_id
                    for position in self._paper.positions.values()
                    if position.market_id == trade.market_id
                ),
                "",
            )
        )
        if book is None:
            entry_order = next(
                (
                    order
                    for order in self._paper.orders.values()
                    if order.market_id == trade.market_id and order.purpose == "ENTRY"
                ),
                None,
            )
            book = (
                self._book_cache.get(entry_order.token_id)
                if entry_order is not None
                else None
            )
        available_depth = (
            book.bid_depth_at_or_above(trade.exit_price)
            if book is not None
            else Decimal(0)
        )
        result = self._dry_run_execution.submit(
            DryRunOrderIntent(
                client_order_id=f"exit-{trade.trade_id}",
                market_id=trade.market_id,
                token_id=book.token_id if book is not None else "",
                side=OrderSide.SELL,
                time_in_force=TimeInForce.FOK,
                price=trade.exit_price,
                shares=trade.shares,
                created_at=trade.closed_at,
                book_received_at=self._book_received_at(book),
                available_depth=available_depth,
                full_exit=True,
            ),
            market_stream_connected=self._market_stream_connected(),
        )
        if not result.accepted:
            logger.info(
                "Dry-run live exit rejected trade_id=%s reasons=%s",
                trade.trade_id,
                ",".join(result.reasons),
            )

    def execution_readiness(self) -> dict[str, object]:
        """Expose live-shaped dry-run evidence while real submission stays absent."""

        blockers = [
            "real_order_submission_not_implemented",
            "signer_not_configured",
            "authenticated_user_stream_not_configured",
            "geoblock_not_verified",
            "manual_live_approval_missing",
        ]
        if not self._market_stream_connected():
            blockers.append("market_stream_disconnected")
        if self._paper_persistence_error:
            blockers.append("paper_persistence_unhealthy")
        if self._paper_weather_refresh_error:
            blockers.append("weather_provider_unhealthy")
        if self._paper_forecast_refresh_error:
            blockers.append("forecast_provider_unhealthy")
        snapshot = asdict(self._dry_run_execution.snapshot())
        return {
            "mode": "dry_run",
            "ready_for_live": False,
            "execution_remains_disabled": True,
            "blockers": sorted(set(blockers)),
            "order_policy": {
                "entry_time_in_force": ["GTC", "FOK"],
                "exit_time_in_force": "FOK",
                "full_exit_required": True,
                "final_exit_price": str(self._settings.paper_exit_final),
                "max_book_age_seconds": min(
                    self._settings.paper_entry_book_max_age_seconds,
                    self._settings.paper_exit_book_max_age_seconds,
                ),
                "max_order_notional": str(self._settings.paper_max_order_notional),
                "cancel_on_disconnect": True,
            },
            "performance": {
                "decision_cycle_ms": self._paper_last_cycle_ms,
                "market_reaction_latency_ms": self._paper_last_reaction_latency_ms,
                "market_stream_connected": self._market_stream_connected(),
                "market_stream_connections": len(self._market_streams),
                "market_stream_tokens": len(self._market_stream_tokens),
                "persistence_queue_depth": self._paper_persistence_queue.qsize(),
                "persistence_queue_capacity": (
                    self._settings.paper_persistence_queue_max_batches
                ),
                "persistence_dropped_batches": (
                    self._paper_persistence_dropped_batches
                ),
            },
            "dry_run_router": snapshot,
        }

    def _maybe_send_daily_summary(self, now: datetime) -> None:
        if not (
            self._settings.telegram_daily_summary_enabled
            and self._settings.telegram_enabled
        ):
            return
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        local_now = now.astimezone(timezone)
        summary_date = local_now.date()
        if summary_date in self._telegram_summary_dates:
            return
        summary_time = (
            self._settings.telegram_daily_summary_hour,
            self._settings.telegram_daily_summary_minute,
        )
        if (local_now.hour, local_now.minute) < summary_time:
            return
        trades = [
            trade
            for trade in self._paper.closed_trades
            if trade.closed_at.astimezone(timezone).date() == summary_date
        ]
        total = sum((trade.pnl for trade in trades), Decimal(0))
        wins = sum(1 for trade in trades if trade.pnl > 0)
        losses = sum(1 for trade in trades if trade.pnl < 0)
        sign = "+" if total >= 0 else ""
        result = "✅ GANANCIA" if total >= 0 else "🔴 PÉRDIDA"
        account = self._paper.account()
        self._telegram.notify(
            "\n".join(
                (
                    f"<b>📊📅 RESUMEN DIARIO · {result}</b>",
                    "<code>🧪 PAPER · SHADOW</code>",
                    "────────────────────",
                    f"🗓 <b>Fecha</b>  {_telegram_text(summary_date)}",
                    f"💰 <b>P&amp;L</b>  <code>{sign}${total:.2f}</code>",
                    f"🔁 <b>Operaciones cerradas</b>  {len(trades)}",
                    f"✅ <b>Ganadas</b>  {wins}   ·   🔴 <b>Pérdidas</b>  {losses}",
                    f"🏦 <b>Equity</b>  <code>${account.equity:.2f}</code>",
                    f"📦 <b>Posiciones abiertas</b>  {account.open_positions}",
                )
            )
        )
        self._telegram_summary_dates.add(summary_date)

    async def _handle_telegram_command(self, raw_command: str) -> str:
        command = raw_command.strip().split(maxsplit=1)[0].casefold().split("@", 1)[0]
        if command in {"/ayuda", "/help", "/start"}:
            return (
                "<b>🤖 WEATHER TRADER · PAPER</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "<b>Comandos disponibles</b>\n"
                "<code>/estado</code> · banca y P&amp;L\n"
                "<code>/hoy</code> · operaciones cerradas\n"
                "<code>/posiciones</code> · posiciones abiertas\n"
                "<code>/ordenes</code> · órdenes abiertas\n"
                "<code>/ayuda</code> · esta ayuda"
            )
        if command == "/estado":
            account = self._paper.account()
            pnl_sign = "+" if account.realized_pnl >= 0 else ""
            unrealized_sign = "+" if account.unrealized_pnl >= 0 else ""
            available_sign = "✅" if account.available_to_deploy > 0 else "⏸️"
            return "\n".join(
                (
                    "<b>📊💼 ESTADO DEL BOT · PAPER</b>",
                    "<code>🧪 SHADOW MODE</code>",
                    "────────────────────",
                    "",
                    f"🏦 <b>Equity</b>  <code>${account.equity:.2f}</code>",
                    f"💵 <b>Efectivo</b>  <code>${account.cash:.2f}</code>",
                    f"📈 <b>P&amp;L realizado</b>  <code>{pnl_sign}${account.realized_pnl:.2f}</code>",
                    f"📉 <b>P&amp;L abierto</b>  <code>{unrealized_sign}${account.unrealized_pnl:.2f}</code>",
                    "",
                    f"{available_sign} <b>Disponible para operar</b>  <code>${account.available_to_deploy:.2f}</code>",
                    f"🛡️ <b>Reserva</b>  <code>${account.reserve:.2f}</code>",
                    f"🔥 <b>Capital desplegado</b>  <code>${account.deployed:.2f}</code>",
                    "",
                    f"📦 <b>Posiciones</b>  {account.open_positions}   ·   🧾 <b>Órdenes</b>  {account.open_orders}",
                    f"✅ <b>Ganadas</b>  {account.wins}   ·   🔴 <b>Pérdidas</b>  {account.losses}",
                    f"🔔 <b>Señales hoy</b>  {account.signals_today}   ·   🎯 <b>Llenados</b>  {account.fills_today}",
                )
            )
        if command == "/hoy":
            timezone = ZoneInfo(self._settings.paper_trading_timezone)
            today = datetime.now(UTC).astimezone(timezone).date()
            trades = [
                trade
                for trade in self._paper.closed_trades
                if trade.closed_at.astimezone(timezone).date() == today
            ]
            total = sum((trade.pnl for trade in trades), Decimal(0))
            sign = "+" if total >= 0 else ""
            wins = sum(1 for trade in trades if trade.pnl > 0)
            losses = sum(1 for trade in trades if trade.pnl < 0)
            best = max((trade.pnl for trade in trades), default=Decimal(0))
            worst = min((trade.pnl for trade in trades), default=Decimal(0))
            avg_hold = (
                sum((trade.hold_seconds for trade in trades), Decimal(0))
                / Decimal(len(trades))
                if trades
                else Decimal(0)
            )
            lines = [
                "<b>📅📈 RESULTADOS DE HOY · PAPER</b>",
                "<code>🧪 SHADOW MODE</code>",
                "────────────────────",
                f"🗓 <b>Fecha</b>  {_telegram_text(today)}",
                f"💰 <b>P&amp;L total</b>  <code>{sign}${total:.2f}</code>",
                f"🔁 <b>Operaciones cerradas</b>  {len(trades)}",
                f"✅ <b>Ganadas</b>  {wins}   ·   🔴 <b>Pérdidas</b>  {losses}",
                f"🏆 <b>Mejor</b>  <code>+${best:.2f}</code>   ·   🧊 <b>Peor</b>  <code>${worst:.2f}</code>",
                f"⏱️ <b>Duración media</b>  <code>{avg_hold:.1f}s</code>",
                "",
                "<b>🧾 Últimos cierres</b>",
            ]
            if not trades:
                lines.append("🌙 Sin operaciones cerradas todavía hoy.")
            for trade in trades[-8:][::-1]:
                trade_sign = "+" if trade.pnl >= 0 else ""
                icon = "✅" if trade.pnl >= 0 else "🔴"
                lines.append(
                    f"{icon} <b>{_telegram_text(trade.city)}</b> · {trade.outcome}  "
                    f"<code>{trade_sign}${trade.pnl:.2f}</code>  ·  {trade.exit_price:.2f}"
                )
            return "\n".join(lines)
        if command == "/posiciones":
            if not self._paper.positions:
                recent_trades = sorted(
                    self._paper.closed_trades,
                    key=lambda item: item.closed_at,
                    reverse=True,
                )[:8]
                lines = [
                    "<b>📦 POSICIONES · PAPER</b>",
                    "<code>🧪 SHADOW MODE</code>",
                    "────────────────────",
                    "🟢 <b>No hay posiciones abiertas</b>",
                    "⚡ El bot las cierra rápidamente cuando llegan al objetivo.",
                ]
                if recent_trades:
                    lines.extend(("", "<b>🕘 Últimas posiciones cerradas</b>"))
                    for trade in recent_trades:
                        icon = "✅" if trade.pnl >= 0 else "🔴"
                        pnl_sign = "+" if trade.pnl >= 0 else ""
                        lines.append(
                            f"{icon} {_telegram_text(trade.city)} · {trade.outcome}  "
                            f"<code>{pnl_sign}${trade.pnl:.2f}</code>  · {trade.exit_price:.2f}"
                        )
                return "\n".join(lines)
            lines = [
                "<b>📦 POSICIONES ABIERTAS · PAPER</b>",
                "<code>🧪 SHADOW MODE</code>",
                "────────────────────",
            ]
            now = datetime.now(UTC)
            for position in list(self._paper.positions.values())[:12]:
                best_bid = (
                    f"{position.best_bid:.2f}" if position.best_bid is not None else "—"
                )
                best_ask = (
                    f"{position.best_ask:.2f}" if position.best_ask is not None else "—"
                )
                lines.append(
                    f"🌎 <b>{_telegram_text(position.city)}</b> · 🎲 {position.outcome}\n"
                    f"  📦 {position.shares:.2f} acciones · 📥 {position.average_entry:.2f} · "
                    f"💰 {position.unrealized_pnl:+.2f}\n"
                    f"  📗 comprador {best_bid} · 📕 vendedor {best_ask} · "
                    f"🎯 salida {position.exit_order_price:.2f}\n"
                    f"  🌊 profundidad {position.exit_bid_depth:.2f} · "
                    f"🚦 cola {position.exit_queue_ahead_shares:.2f} · "
                    f"⏱️ {_short_duration((now - position.opened_at).total_seconds())}\n"
                    f"  🔎 {_telegram_text(_position_exit_status(position.exit_status))}"
                )
            return "\n".join(lines)
        if command == "/ordenes":
            orders = [
                order
                for order in self._paper.orders.values()
                if order.status in {"OPEN", "PARTIAL"}
            ]
            if not orders:
                recent_orders = sorted(
                    self._paper.orders.values(),
                    key=lambda item: item.submitted_at,
                    reverse=True,
                )[:8]
                lines = [
                    "<b>🧾 ÓRDENES · PAPER</b>",
                    "<code>🧪 SHADOW MODE</code>",
                    "────────────────────",
                    "🟢 <b>No hay órdenes pendientes</b>",
                    "⚡ Las órdenes llenadas pasan rápidamente a historial.",
                ]
                if recent_orders:
                    lines.extend(("", "<b>🕘 Actividad reciente</b>"))
                    for order in recent_orders:
                        icon = "✅" if order.status == "FILLED" else "⏳"
                        lines.append(
                            f"{icon} {_telegram_text(order.city)} · {order.side} {order.outcome}  "
                            f"<code>{order.status}</code> · {order.limit_price:.2f}"
                        )
                return "\n".join(lines)
            lines = [
                "<b>🧾 ÓRDENES ABIERTAS · PAPER</b>",
                "<code>🧪 SHADOW MODE</code>",
                "────────────────────",
            ]
            for order in orders[:12]:
                lines.append(
                    f"🔔 <b>{_telegram_text(order.city)}</b> · {order.side} {order.outcome}\n"
                    f"  📦 {order.remaining_shares:.2f} acciones @ 🏷️ {order.limit_price:.2f}"
                )
            return "\n".join(lines)
        return "Comando no reconocido. Usa <code>/ayuda</code>."

    def health(self) -> dict[str, str | int | float | None]:
        if self.last_success_at is not None:
            state = "ok" if self.last_error is None else "degraded"
        else:
            state = "starting" if self.last_error is None else "degraded"
        recent_signals = self._paper.signals[-500:]
        rejection_reasons = Counter(
            reason
            for signal in recent_signals
            if not signal.allowed
            for reason in signal.reasons
        )
        recent_trades = self._paper.closed_trades[-100:]
        average_hold_seconds = (
            float(
                sum((trade.hold_seconds for trade in recent_trades), Decimal(0))
                / Decimal(len(recent_trades))
            )
            if recent_trades
            else None
        )
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        fresh_book_count = sum(
            1
            for book in self._book_cache.values()
            if book.synchronized
            and (book.received_at_ms or book.timestamp_ms) is not None
            and 0
            <= now_ms - int(book.received_at_ms or book.timestamp_ms or 0)
            <= self._settings.paper_entry_book_max_age_seconds * 1000
        )
        return {
            "status": state,
            "last_success_at": (
                self.last_success_at.isoformat() if self.last_success_at else None
            ),
            "last_error": self.last_error,
            "paper_last_cycle_at": (
                self._paper.last_cycle_at.isoformat()
                if self._paper.last_cycle_at
                else None
            ),
            "paper_last_error": self._paper.last_error,
            "paper_cycle_ms": self._paper_last_cycle_ms,
            "paper_reaction_latency_ms": self._paper_last_reaction_latency_ms,
            "paper_last_market_update_at": (
                self._paper_last_market_update_at.isoformat()
                if self._paper_last_market_update_at
                else None
            ),
            "paper_market_update_count": self._paper_market_update_count,
            "paper_recent_signal_count": len(recent_signals),
            "paper_recent_authorized_signal_count": sum(
                int(signal.allowed) for signal in recent_signals
            ),
            "paper_recent_top_rejection_reasons": ",".join(
                f"{reason}:{count}"
                for reason, count in rejection_reasons.most_common(8)
            ),
            "paper_recent_closed_trade_count": len(recent_trades),
            "paper_recent_average_hold_seconds": average_hold_seconds,
            "paper_anomaly_open_order_count": sum(
                1
                for order in self._paper.orders.values()
                if order.status in {"OPEN", "PARTIAL"}
                and order.limit_price
                < self._settings.paper_anomaly_entry_ceiling
            ),
            "paper_armed_full_exit_count": sum(
                int(position.exit_order_submitted_at is not None)
                for position in self._paper.positions.values()
            ),
            "paper_market_stream_connected": int(self._market_stream_connected()),
            "paper_market_stream_connections": len(self._market_streams),
            "paper_market_stream_connected_connections": sum(
                int(stream.connected) for stream in self._market_streams
            ),
            "paper_market_stream_reconnects": sum(
                stream.reconnect_count for stream in self._market_streams
            ),
            "paper_market_stream_desync_repairs": sum(
                stream.desync_count for stream in self._market_streams
            ),
            "paper_market_stream_token_count": len(self._market_stream_tokens),
            "paper_market_stream_shard_sizes": ",".join(
                str(len(shard)) for shard in self._market_stream_token_shards
            ),
            "paper_market_stream_error": ",".join(
                sorted(
                    {
                        stream.last_error
                        for stream in self._market_streams
                        if stream.last_error
                    }
                )
            )
            or None,
            "paper_market_stream_last_message_at": (
                max(
                    (
                        stream.last_message_at
                        for stream in self._market_streams
                        if stream.last_message_at is not None
                    ),
                    default=None,
                ).isoformat()
                if any(
                    stream.last_message_at is not None
                    for stream in self._market_streams
                )
                else None
            ),
            "paper_book_cache_count": len(self._book_cache),
            "paper_fresh_book_count": fresh_book_count,
            "paper_stale_or_desynchronized_book_count": (
                len(self._book_cache) - fresh_book_count
            ),
            "paper_exit_queue_ahead_shares": float(
                sum(
                    (
                        position.exit_queue_ahead_shares
                        for position in self._paper.positions.values()
                    ),
                    Decimal(0),
                )
            ),
            "paper_exit_ready_position_count": sum(
                int(
                    position.best_bid is not None
                    and position.best_bid >= position.exit_order_price
                    and position.exit_bid_depth >= position.shares
                )
                for position in self._paper.positions.values()
            ),
            "paper_book_reconciled_at": (
                self._book_reconciled_at.isoformat()
                if self._book_reconciled_at
                else None
            ),
            "paper_weather_refresh_error": self._paper_weather_refresh_error,
            "paper_forecast_refresh_error": self._paper_forecast_refresh_error,
            "paper_forecast_refresh_ms": self._paper_forecast_refresh_ms,
            "paper_forecast_http_requests": self._forecast.request_attempt_count,
            "paper_forecast_http_retries": self._forecast.retry_count,
            "paper_forecast_http_successes": self._forecast.successful_response_count,
            "paper_forecast_model_locations_requested": (
                self._forecast.requested_model_locations
            ),
            "paper_forecast_weighted_calls_today": (
                self._forecast.weighted_calls_today
            ),
            "paper_forecast_daily_weighted_budget": (
                self._settings.open_meteo_daily_weighted_call_budget
            ),
            "paper_forecast_parse_failures": (
                self._forecast.station_parse_failure_count
            ),
            "paper_forecast_last_skipped_stations": ",".join(
                sorted(self._forecast.last_station_errors)
            ),
            "paper_discovered_market_count": self._paper_discovered_market_count,
            "paper_prepared_market_count": self._paper_prepared_market_count,
            "paper_candidate_count": self._paper_candidate_count,
            "paper_station_count": self._paper_station_count,
            "paper_weather_station_count": self._paper_weather_station_count,
            "paper_forecast_station_count": self._paper_forecast_station_count,
            "paper_forecast_member_count_min": min(
                (item.member_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_forecast_member_count_max": max(
                (item.member_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_forecast_model_count_min": min(
                (item.model_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_forecast_model_count_max": max(
                (item.model_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_persistence_queue_depth": self._paper_persistence_queue.qsize(),
            "paper_persistence_queue_capacity": (
                self._settings.paper_persistence_queue_max_batches
            ),
            "paper_persistence_dropped_batches": (
                self._paper_persistence_dropped_batches
            ),
            "paper_persistence_error": self._paper_persistence_error,
            "paper_last_persisted_at": (
                self._paper_last_persisted_at.isoformat()
                if self._paper_last_persisted_at
                else None
            ),
            "paper_persistence_ms": self._paper_last_persistence_ms,
            "paper_persisted_signals": self._paper_last_persisted_signals,
        }
