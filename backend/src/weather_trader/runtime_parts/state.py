"""Every attribute the runtime layers share."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx

from weather_trader.analysis.confirmation_study import ConfirmationStudy
from weather_trader.analysis.decision_journal import PaperDecisionJournal
from weather_trader.analysis.race_log import Crossing, RaceLog
from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.database import (
    Database,
    DisabledDiscoveryRepository,
    DisabledPaperRepository,
    DiscoveryRepository,
    PaperRepository,
)
from weather_trader.discovery.gamma import GammaClient
from weather_trader.discovery.service import TEMPERATURE_MARKET, MarketDiscoveryService
from weather_trader.domain.models import Observation, StationMetadata
from weather_trader.execution import (
    DryRunExecutionPolicy,
    DryRunExecutionRouter,
    LiveExecutionConfig,
    LiveExecutionRouter,
)
from weather_trader.market_data import ClobMarketDataClient, LocalOrderBook, MarketWebSocketClient
from weather_trader.market_data.projections import BookProjections
from weather_trader.notifications import TelegramNotifier
from weather_trader.paper import (
    PaperCandidate,
    PaperCheckpointStore,
    PaperTradingEngine,
    SignalAuditCompactor,
    StationExtrema,
)
from weather_trader.paper.distribution import DistributionLane
from weather_trader.resolution_rules import ResolutionRulesParser
from weather_trader.runtime_parts.batches import _PaperPersistenceBatch
from weather_trader.runtime_parts.universe import MarketIndex
from weather_trader.signals.temperature_market import TemperatureQuestionParser
from weather_trader.weather import (
    AviationWeatherProvider,
    CheckWxObservationProvider,
    EnsembleExtremeForecast,
    NationalWeatherServiceProvider,
    OpenMeteoEnsembleProvider,
    ResolutionSourceVerifier,
    SynopticObservationProvider,
    TgftpObservationProvider,
    WeatherCompanyObservationProvider,
    WeatherGovTimeseriesProvider,
    WeatherUndergroundDailyProvider,
)
from weather_trader.weather.hko import HkoObservationProvider
from weather_trader.weather.nbm import NbmHourlyProvider
from weather_trader.weather.tgftp_cycle import TgftpCycleProvider


class RuntimeState:
    """Every attribute the runtime layers share."""

    # Defaults for state added after many tests began building the runtime with
    # ``__new__``; real instances overwrite them in ``__init__``.
    _hko: HkoObservationProvider | None = None
    _nbm: NbmHourlyProvider | None = None
    _tgftp_cycle: TgftpCycleProvider | None = None
    _race_log: RaceLog | None = None
    _study: ConfirmationStudy | None = None
    _on_crossing: Callable[[Crossing, LocalOrderBook | None], None] | None = None
    _market_index: MarketIndex | None = None
    _paper_hko_refresh_error: str | None = None
    _paper_hko_last_refresh_at: datetime | None = None
    _publish_minutes_seeded = False
    _paper_hot_weather_window_station_count = 0

    @property
    def _pending_official(self) -> dict[str, datetime]:
        if not hasattr(self, "_pending_official_rows"):
            self._pending_official_rows: dict[str, datetime] = {}
        return self._pending_official_rows

    @property
    def _publish_minutes(self) -> dict[str, deque[float]]:
        if not hasattr(self, "_publish_minutes_store"):
            self._publish_minutes_store: dict[str, deque[float]] = {}
        return self._publish_minutes_store

    def _contracts(self) -> MarketIndex:
        index = self._market_index
        if (index is None or index.markets is not self._read_model.markets
                or index.specs is not self._read_model.specs):
            index = self._market_index = MarketIndex(self._read_model, self._question_parser)
        return index

    def _source_valid_until(self, url: str | None) -> datetime:
        verdict = self._verified_sources.get(url or "")
        if verdict is None or not verdict[0]:
            return datetime.min.replace(tzinfo=UTC)
        return verdict[1] + timedelta(seconds=self._settings.resolution_source_verify_ttl_seconds)

    def _on_new_market(self, market_id: str, question: str) -> None:
        if market_id not in self._read_model.markets and TEMPERATURE_MARKET.search(question):
            self._discovery_notice_count += 1
            self._discovery_wakeup.set()

    def __init__(self, settings: Settings, read_model: ReadModel) -> None:
        package_root = Path(__file__).resolve().parent.parent
        code = hashlib.sha256()
        for module in sorted(package_root.rglob("*.py")):
            code.update(module.relative_to(package_root).as_posix().encode())
            code.update(module.read_bytes())
        self._code_revision = code.hexdigest()[:16]
        # Allowlist only configuration that explains entry and simulation behavior.
        self._paper_profile = {
            "starting_bankroll": str(settings.paper_bankroll),
            "base_deploy_limit": str(settings.paper_deploy_limit),
            "daily_loss_fraction": str(settings.paper_daily_loss_fraction),
            "limit_open_daily_risk": settings.paper_limit_open_daily_risk,
            "daily_risk_slots": settings.paper_daily_risk_slots,
            "minimum_order_notional": str(settings.paper_min_order_notional),
            "primary_confirmation_seconds": settings.paper_first_mover_primary_confirmation_seconds,
            "forecast_enabled": settings.paper_forecast_ensemble_enabled,
            "probabilistic_entry_enabled": settings.paper_probabilistic_entry_enabled,
            "monotonic_confirmation_required": settings.paper_require_monotonic_confirmation,
            "contractual_seal_required": settings.paper_require_contractual_seal,
            "engine_entries_enabled": settings.paper_engine_entries_enabled,
            "distribution_enabled": settings.distribution_enabled,
            "forecast_base_order_notional": str(settings.paper_probabilistic_entry_max_order_notional),
            "forecast_min_probability": str(settings.paper_probabilistic_entry_min_probability),
            "forecast_min_net_edge": str(settings.paper_probabilistic_entry_min_net_edge),
            "forecast_min_ask_price": str(settings.paper_probabilistic_entry_min_ask_price),
            "taker_simulation_latency_ms": settings.paper_taker_simulation_latency_ms,
            "station_day_loss_fraction": str(settings.paper_station_day_loss_fraction),
        }
        profile = hashlib.sha256(json.dumps(self._paper_profile, sort_keys=True).encode())
        self._paper_profile_revision = profile.hexdigest()[:12]
        self._paper_journal = (
            PaperDecisionJournal(
                Path(settings.paper_decision_journal_path),
                rejected_retention=timedelta(
                    hours=settings.paper_decision_journal_rejected_retention_hours
                ),
            )
            if settings.paper_decision_journal_path else None
        )
        self._paper_journal_error: str | None = None
        self._settings = settings
        self._read_model = read_model
        self._database = Database(settings.database_url)
        self._repository: DiscoveryRepository | DisabledDiscoveryRepository
        self._paper_repository: PaperRepository | DisabledPaperRepository
        if settings.database_enabled:
            self._repository = DiscoveryRepository(self._database.sessions)
            self._paper_repository = PaperRepository(self._database.sessions)
        else:
            # No database server: the engine never connects (the SQLAlchemy
            # engine is lazy), and a missing audit mirror is not an outage.
            self._repository = DisabledDiscoveryRepository()
            self._paper_repository = DisabledPaperRepository()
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
        self._discovery_wakeup = asyncio.Event()
        self._discovery_notice_count = 0
        self._discovery_recent_count = 0
        self._discovery_recent_error: str | None = None
        self._discovery_recent_at: datetime | None = None
        self._discovery_added_count = 0
        self._discovery_recovered_count = 0
        self._discovery_retry_error: str | None = None
        self._source_retry_at: dict[str, datetime] = {}
        self._source_failures: dict[str, int] = {}
        self._sources_waiting_for_date: set[str] = set()
        self._market_stream = MarketWebSocketClient(
            on_new_market=self._on_new_market, on_book_invalidated=self._invalidate_book,
        )
        self._projections = BookProjections()
        self._market_streams: list[MarketWebSocketClient] = [self._market_stream]
        self._stream_by_token: dict[str, MarketWebSocketClient] = {}
        self._market_stream_stop: asyncio.Event | None = None
        self._market_stream_task: asyncio.Task[None] | None = None
        self._market_stream_stops: list[asyncio.Event] = []
        self._market_stream_tasks: list[asyncio.Task[None]] = []
        self._market_stream_token_shards: tuple[tuple[str, ...], ...] = ()
        self._market_stream_tokens: tuple[str, ...] = ()
        self._weather = AviationWeatherProvider()
        self._primary_weather = WeatherUndergroundDailyProvider(
            timeout_seconds=settings.http_timeout_seconds
        )
        checkwx_api_key = (
            settings.checkwx_api_key.get_secret_value()
            if settings.checkwx_api_key is not None
            else None
        )
        # tgftp measured ahead of both AWC and CheckWX on the same reports and
        # is unmetered, so it owns the fast lane unless explicitly disabled.
        # CheckWX stays as the fallback for deployments without it.
        if settings.tgftp_enabled:
            self._fast_weather: (
                TgftpObservationProvider | CheckWxObservationProvider | None
            ) = TgftpObservationProvider(
                base_url=str(settings.tgftp_base_url),
                station_limit=settings.tgftp_station_count,
            )
        elif checkwx_api_key:
            self._fast_weather = CheckWxObservationProvider(
                checkwx_api_key,
                base_url=str(settings.checkwx_base_url),
                station_limit=settings.paper_fast_weather_station_count,
                daily_request_budget=settings.checkwx_daily_request_budget,
            )
        else:
            self._fast_weather = None
        twc_api_key = (
            settings.twc_api_key.get_secret_value()
            if settings.twc_api_key is not None
            else None
        )
        self._twc_weather = (
            WeatherCompanyObservationProvider(
                twc_api_key,
                base_url=str(settings.twc_base_url),
            )
            if settings.twc_enabled and twc_api_key
            else None
        )
        synoptic_token = (
            settings.synoptic_token.get_secret_value()
            if settings.synoptic_token is not None
            else None
        )
        self._synoptic_weather = (
            SynopticObservationProvider(
                synoptic_token,
                base_url=str(settings.synoptic_base_url),
            )
            if settings.synoptic_enabled and synoptic_token
            else None
        )
        # A separate instance from self._fast_weather: that one is exclusive
        # with tgftp and races for speed, this one only ever runs alongside
        # it as a slower, independent corroboration read -- the two must not
        # share request-count/budget bookkeeping.
        self._checkwx_corroboration = (
            CheckWxObservationProvider(
                checkwx_api_key,
                base_url=str(settings.checkwx_base_url),
                station_limit=settings.paper_fast_weather_station_count,
                daily_request_budget=settings.checkwx_daily_request_budget,
            )
            if settings.checkwx_corroboration_enabled and checkwx_api_key
            else None
        )
        self._nws_weather = (
            NationalWeatherServiceProvider(
                httpx.AsyncClient(
                    base_url=settings.nws_base_url,
                    headers={"User-Agent": "weather-trader/0.1 (+operations)"},
                    timeout=settings.http_timeout_seconds,
                )
            )
            if settings.nws_enabled
            else None
        )
        self._source_verifier = ResolutionSourceVerifier(
            settings.allowed_resolution_hosts,
            aviation_quota=self._weather.quota,
            timeout_seconds=settings.http_timeout_seconds,
        )
        self._verified_sources: dict[str, tuple[bool, datetime]] = {}
        self._paper_verified_source_count = 0
        self._paper_unverified_source_count = 0
        self._nws_extrema_cache: dict[tuple[str, date], StationExtrema] = {}
        self._paper_nws_refresh_error: str | None = None
        self._paper_nws_station_count = 0
        self._paper_nws_last_refresh_at: datetime | None = None
        # Same contractual role as _nws_weather, for the non-US ("K") stations
        # api.weather.gov cannot serve. Kept in its own cache because the NWS
        # cache is pruned against the K-only key set.
        use_synoptic_account_for_intl_timeseries = bool(
            settings.weather_gov_timeseries_use_synoptic_account and synoptic_token
        )
        self._weather_gov_timeseries = (
            WeatherGovTimeseriesProvider(
                api_key=synoptic_token if use_synoptic_account_for_intl_timeseries else None,
                token=(
                    None
                    if use_synoptic_account_for_intl_timeseries
                    else settings.weather_gov_timeseries_token
                ),
                base_url=str(settings.weather_gov_timeseries_base_url),
                timeout_seconds=settings.http_timeout_seconds,
            )
            if settings.weather_gov_timeseries_enabled
            and (
                use_synoptic_account_for_intl_timeseries
                or settings.weather_gov_timeseries_token.strip()
            )
            else None
        )
        self._intl_timeseries_extrema_cache: dict[tuple[str, date], StationExtrema] = {}
        self._paper_intl_timeseries_refresh_error: str | None = None
        self._paper_intl_timeseries_station_count = 0
        self._paper_intl_timeseries_priority_station_count = 0
        self._paper_intl_timeseries_last_refresh_at: datetime | None = None
        self._intl_timeseries_full_refreshed_at: datetime | None = None
        self._hko = HkoObservationProvider() if settings.hko_enabled else None
        self._paper_hko_refresh_error: str | None = None
        self._paper_hko_last_refresh_at: datetime | None = None
        self._nbm = (
            NbmHourlyProvider(
                base_url=settings.nbm_base_url,
                max_bias_celsius=settings.paper_forecast_max_bias_celsius,
                sigma_floor_fahrenheit=settings.nbm_sigma_floor_fahrenheit,
                max_cycle_age=timedelta(seconds=settings.nbm_max_cycle_age_seconds),
            )
            if settings.nbm_enabled
            else None
        )
        # NBM fallback forecasts for stations' running day; consulted only
        # when Open-Meteo has none for the same (station, day).
        self._nbm_forecast_cache: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        self._nbm_checked_at: datetime | None = None
        self._tgftp_cycle = (
            TgftpCycleProvider(base_url=settings.tgftp_base_url)
            if settings.tgftp_cycle_enabled
            else None
        )
        self._paper_tgftp_cycle_error: str | None = None
        self._race_log = (
            RaceLog(
                Path(settings.paper_race_log_path),
                correction_buffer=settings.paper_monotonic_correction_buffer,
                max_book_age_seconds=settings.paper_entry_book_max_age_seconds,
                started_at=datetime.now(UTC), defer_writes=True,
            )
            if settings.paper_race_log_path
            else None
        )
        self._study = (
            ConfirmationStudy(settings, Path(settings.paper_confirmation_study_path))
            if self._race_log is not None and settings.paper_confirmation_study_path else None
        )
        self._paper_tgftp_cycle_rows = 0
        self._paper_tgftp_cycle_last_poll_at: datetime | None = None
        self._paper_nbm_refresh_error: str | None = None
        self._paper_nbm_last_rebuild_at: datetime | None = None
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
            daily_weighted_call_budget=(settings.open_meteo_daily_weighted_call_budget),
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
        self._live_execution = LiveExecutionRouter(
            LiveExecutionConfig(
                enabled=settings.live_execution_enabled,
                manual_approval=settings.live_manual_approval,
                private_key=(
                    settings.live_private_key.get_secret_value()
                    if settings.live_private_key is not None
                    else None
                ),
                api_key=(
                    settings.live_api_key.get_secret_value()
                    if settings.live_api_key is not None
                    else None
                ),
                api_secret=(
                    settings.live_api_secret.get_secret_value()
                    if settings.live_api_secret is not None
                    else None
                ),
                api_passphrase=(
                    settings.live_api_passphrase.get_secret_value()
                    if settings.live_api_passphrase is not None
                    else None
                ),
                funder=settings.live_funder_address,
                signature_type=settings.live_signature_type,
                max_total_notional=settings.live_max_total_notional,
                max_order_notional=settings.live_max_order_notional,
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
        self._official_wakeup = asyncio.Event()
        self._official_refreshes = 0
        self._official_error: str | None = None
        # `_extrema` is called once per live market each cycle (~1k calls) but
        # only ever resolves ~50 distinct (station, timezone, date) triples, and
        # each call used to linearly scan the whole 54h observation cache with a
        # per-row timezone conversion. Bump `_weather_cache_revision` on every
        # mutation of `_weather_cache`; the station index and the extrema memo
        # below are both rebuilt lazily only when that revision moves, so a run
        # of cycles between weather refreshes reuses the work.
        self._weather_cache_revision = 0
        self._weather_cache_by_station: dict[str, list[Observation]] = {}
        self._weather_cache_index_revision = -1
        self._extrema_memo: dict[tuple[str, str, date, bool, bool], StationExtrema | None] = {}
        self._extrema_memo_revision = -1
        # TWC Currents On Demand is blended data. Keep it outside the execution
        # extrema cache so it can accelerate WU refreshes without silently
        # becoming contractual evidence.
        self._twc_weather_cache: dict[str, Observation] = {}
        self._primary_extrema_cache: dict[tuple[str, date], StationExtrema] = {}
        # Stopwatches for the contractual confirmation path, which measured ~14
        # minutes behind the observation and is what actually gates entry.
        # Separating them tells apart a late trigger, a slow fetch, and a
        # contractual page that is simply published behind - only the first two
        # are ours to fix.
        self._primary_source_marked_at: dict[str, datetime] = {}
        self._primary_source_trigger_delays: list[float] = []
        self._primary_source_fetch_ms: list[float] = []
        self._primary_source_page_lags: list[float] = []
        # Station -> last poll that returned any report for it. Bounded by the
        # station count, so it needs no pruning.
        self._weather_confirmed_at: dict[tuple[str, str], datetime] = {}
        self._primary_source_full_refreshed_at: datetime | None = None
        self._primary_source_last_station_refresh: dict[str, datetime] = {}
        self._primary_source_retry_until: dict[str, datetime] = {}
        self._weather_refreshed_at: datetime | None = None
        self._hot_weather_refreshed_at: datetime | None = None
        # Station -> minutes-of-hour at which its recent new reports reached us.
        self._publish_minutes_seeded = False
        self._paper_hot_weather_window_station_count = 0
        self._fast_weather_refreshed_at: datetime | None = None
        self._twc_weather_refreshed_at: datetime | None = None
        self._forecast_cache: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        self._forecast_refreshed_at: datetime | None = None
        # Weighted calls the last full ensemble refresh charged; paces the
        # scheduled refresh so the free daily quota lasts to the UTC reset.
        self._forecast_full_refresh_cost = 0
        self._forecast_attempted_station_ids: set[tuple[str, date]] = set()
        self._station_metadata_cache: dict[str, StationMetadata] = {}
        self._book_cache: dict[str, LocalOrderBook] = {}
        self._book_reconciled_at: datetime | None = None
        self._book_targets: set[str] = set()
        self._book_metadata: set[str] = set()
        self._book_invalidations: dict[str, object] = {}
        self._book_refresh_wakeup = asyncio.Event()
        self._book_missing_retry_at: datetime | None = None
        self._book_refresh_error: str | None = None
        self._book_refresh_ms: float | None = None
        self._book_universe_dirty = False
        self._refresh_lock = asyncio.Lock()
        self._paper_lock = asyncio.Lock()
        self._paper_data_lock = asyncio.Lock()
        # A newly published station observation can invalidate several
        # temperature strikes at once. Wake the paper cycle immediately rather
        # than waiting for the periodic safety scan.
        self._paper_cycle_wakeup = asyncio.Event()
        self._paper_hot_weather_wakeup = asyncio.Event()
        self._paper_promoted_station_until: dict[str, datetime] = {}
        self._paper_actionable_station_promotions = 0
        self._paper_checkpoint = PaperCheckpointStore(
            settings.paper_checkpoint_path, backup_interval_seconds=300
        )
        self._paper_checkpoint_lock = asyncio.Lock()
        self._paper_restore_error: str | None = None
        self._paper_checkpoint_error: str | None = None
        self._paper_last_local_checkpoint_at: datetime | None = None
        self._paper_local_checkpoint_retry_at: datetime | None = None
        self._distribution: DistributionLane | None = (
            DistributionLane(
                budget=settings.distribution_budget,
                event_budget=settings.distribution_event_budget,
                max_position_notional=settings.distribution_max_position_notional,
                min_notional=settings.distribution_min_notional,
                max_bins_per_event=settings.distribution_max_bins_per_event,
                min_probability=settings.distribution_min_probability,
                max_entry_price=settings.distribution_max_entry_price,
                min_expected_return=settings.distribution_min_expected_return,
                take_profit_bid=settings.distribution_take_profit_bid,
                overpriced_margin=settings.distribution_overpriced_margin,
                cut_probability=settings.distribution_cut_probability,
                max_events_per_cycle=settings.distribution_max_events_per_cycle,
                max_open_fraction=settings.distribution_max_open_fraction,
                max_expected_return=settings.distribution_max_expected_return,
                books=self._clob.books,
                notify=self._telegram.notify,
            )
            if settings.distribution_enabled
            else None
        )
        self._distribution_store = (
            PaperCheckpointStore(settings.distribution_checkpoint_path)
            if settings.distribution_checkpoint_path
            else None
        )
        # Observation history survives restarts through its own snapshot file
        # (see `weather_cache_checkpoint_path`); it is far bigger than the
        # portfolio aggregate and changes every few seconds, so it must not
        # ride along in the per-batch paper checkpoint above.
        self._weather_cache_store = (
            PaperCheckpointStore(settings.weather_cache_checkpoint_path)
            if settings.weather_cache_checkpoint_path
            else None
        )
        self._weather_cache_saved_revision = -1
        # station -> ((local_date, max_c, min_c), ...) newest first, completed
        # days only; rebuilt hourly by `_refresh_recent_history`.
        self._recent_extremes_cache: dict[str, tuple[tuple[date, Decimal, Decimal], ...]] = {}
        self._recent_history_refreshed_at: datetime | None = None
        self._recent_history_refresh_error: str | None = None
        self._weather_cache_restored_count = 0
        self._weather_cache_last_saved_at: datetime | None = None
        self._paper_persistence_queue: asyncio.Queue[_PaperPersistenceBatch] = asyncio.Queue(
            maxsize=settings.paper_persistence_queue_max_batches
        )
        self._paper_persistence_dropped_batches = 0
        self._paper_persistence_task: asyncio.Task[None] | None = None
        # What the audit database already holds, as `table:id -> payload
        # fingerprint`. The paper engine never drops an order from memory, so
        # without this every batch re-upserted all ~8k of them: `recorded_at`
        # was refreshed to now() on every write, which (a) made
        # `prune_paper_history`'s `recorded_at < before` match nothing, so the
        # retention window could never actually delete an order -- measured
        # 2026-09-06: 8,330 order rows sharing ONE distinct timestamp, 95MB
        # and growing regardless of the configured retention -- and (b) cost a
        # full rewrite of every order on every batch, which is what made a
        # round trip ~1.5s and let the queue overflow into dropped batches.
        # Populated only after a save actually succeeds, so a failed write is
        # retried in full rather than silently skipped.
        self._persisted_audit_fingerprints: dict[str, int] = {}
        self._paper_state_db_backup_at: datetime | None = None
        self._read_model_synced_at: float | None = None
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
        self._paper_reactor_wait_ms: float | None = None
        self._paper_last_market_update_at: datetime | None = None
        self._paper_market_update_count = 0
        # Entry kill switch. No Telegram command sets this today (removed
        # 2026-09-04); kept as the gate `cycle`/`market_update` already check,
        # deliberately in-memory only -- a pause silently surviving a restart
        # would be far more dangerous than one that does not.
        self._paper_entries_paused = False
        self._paper_entries_paused_at: datetime | None = None
        self._paper_weather_refresh_error: str | None = None
        self._paper_hot_weather_refresh_error: str | None = None
        self._paper_hot_weather_station_count = 0
        self._paper_fast_weather_refresh_error: str | None = None
        self._paper_primary_source_refresh_error: str | None = None
        self._paper_primary_source_last_success_at: datetime | None = None
        self._paper_primary_source_station_count = 0
        self._paper_primary_source_disagreement_count = 0
        self._paper_fast_weather_station_count = 0
        self._paper_fast_weather_effective_interval_seconds: float | None = None
        self._paper_twc_weather_refresh_error: str | None = None
        self._paper_twc_weather_station_count = 0
        self._paper_twc_weather_effective_interval_seconds: float | None = None
        self._paper_synoptic_refresh_error: str | None = None
        self._paper_synoptic_station_count = 0
        self._paper_synoptic_covered_station_count = 0
        self._paper_checkwx_corroboration_refresh_error: str | None = None
        self._paper_checkwx_corroboration_station_count = 0
        self._paper_checkwx_corroboration_covered_station_count = 0
        self._paper_checkwx_corroboration_effective_interval_seconds: float | None = None
        self._paper_checkwx_corroboration_priority_station_count = 0
        self._checkwx_corroboration_refreshed_at: datetime | None = None
        self._checkwx_corroboration_full_refreshed_at: datetime | None = None
        self._paper_forecast_refresh_error: str | None = None
        self._paper_forecast_refresh_ms: float | None = None
        self._paper_resolution_last_checked_at: datetime | None = None
        self._paper_resolution_error: str | None = None
        self._paper_resolution_checked_count = 0
        self._paper_resolution_settled_wins = 0
        self._paper_resolution_settled_losses = 0
        self._paper_resolution_closed_unresolved_count = 0
        self._paper_discovered_market_count = 0
        self._paper_prepared_market_count = 0
        self._paper_candidate_count = 0
        self._paper_station_count = 0
        self._paper_weather_station_count = 0
        self._paper_forecast_station_count = 0
        self._paper_candidates: dict[str, PaperCandidate] = {}
        self._paper_outcome_pairs: dict[str, tuple[str, str]] = {}
        self._paper_hot_stream_tokens: tuple[str, ...] = ()
        self._paper_entry_inputs_revision = 0
        self._paper_last_full_entry_revision = -1
        self._paper_force_full_entry_sweep = True
        self._paper_pending_entry_station_ids: set[str] = set()
        self._paper_stream_was_entry_ready = False
        self._paper_full_entry_sweep_count = 0
        self._paper_targeted_entry_sweep_count = 0
        self._paper_targeted_entry_candidate_count = 0
        self._paper_maintenance_sweep_count = 0
        self._paper_weather_bootstrap_station_count = 0
        self._paper_weather_incremental_station_count = 0
        self._tasks: list[asyncio.Task[None]] = []
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None

    def _invalidate_book(self, token: str) -> None:
        if token not in self._book_targets:
            return
        self._book_invalidations[token] = object()
        self._book_metadata.discard(token)
        self._book_cache.pop(token, None)
        self._paper_candidates.pop(token, None)
        self._book_missing_retry_at = None
        self._book_refresh_wakeup.set()

    _PUBLISH_FRESH_SECONDS = 20 * 60
    _PUBLISH_SAMPLES = 8

    # The read model only feeds the HTTP/dashboard view. Rebuilding it costs
    # several full passes over every order ever created plus three sorts, and
    # the market reactor was doing that on every coalesced book event -- the
    # other half of the 96%-of-a-core saturation the profiler found on
    # 2026-09-06. A second of staleness is invisible on a dashboard; a
    # saturated event loop is not, because every book update then queues
    # behind this work.
    _READ_MODEL_MIN_INTERVAL_SECONDS = 1.0

    async def _handle_telegram_command(self, raw_command: str) -> str | list[str]:
        raise NotImplementedError  # provided by TelegramLayer
