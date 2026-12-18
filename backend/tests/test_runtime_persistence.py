import asyncio
import contextlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from weather_trader.config import Settings
from weather_trader.domain.models import (
    DiscoveredMarket,
    Observation,
    Outcome,
    ResolutionSpec,
    TradeStatus,
)
from weather_trader.market_data import LocalOrderBook
from weather_trader.paper import (
    PaperCandidate,
    PaperPosition,
    PaperSignal,
    PaperTradingEngine,
    StationExtrema,
)
from weather_trader.paper.checkpoint import PaperCheckpointStore
from weather_trader.runtime import (
    DiscoveryRuntime,
    _average,
    _PaperPersistenceBatch,
)
from weather_trader.signals.temperature_market import QuestionTemperatureRange
from weather_trader.weather import EnsembleExtremeForecast, WeatherProviderError


class _RepositoryStub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def save(self, **values: Any) -> None:
        self.calls.append(values)


async def test_persistence_worker_merges_queued_batches_and_keeps_latest_state() -> (
    None
):
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(
        execution_mode="paper", paper_persistence_coalesce_ms=0
    )
    runtime._paper_persistence_queue = asyncio.Queue()
    repository = _RepositoryStub()
    runtime._paper_repository = repository
    runtime._paper_persistence_error = None
    runtime._paper_last_persisted_at = None
    runtime._paper_last_persistence_ms = None
    runtime._paper_last_persisted_signals = 0
    runtime._persisted_audit_fingerprints = {}
    runtime._paper_persistence_queue.put_nowait(
        _PaperPersistenceBatch(
            state={"cash": "300"},
            signals=({"id": "signal-1", "payload": {"allowed": False}},),
            orders=(),
            positions=(),
            fills=(),
            mirror_state_to_db=True,
        )
    )
    runtime._paper_persistence_queue.put_nowait(
        _PaperPersistenceBatch(
            state={"cash": "301"},
            signals=(
                {"id": "signal-1", "payload": {"allowed": True}},
                {"id": "signal-2", "payload": {"allowed": False}},
            ),
            orders=({"id": "order-1", "payload": {"status": "FILLED"}},),
            positions=(),
            fills=(),
            mirror_state_to_db=True,
        )
    )

    worker = asyncio.create_task(runtime._run_paper_persistence())
    await asyncio.wait_for(runtime._paper_persistence_queue.join(), timeout=1)
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    assert len(repository.calls) == 1
    assert repository.calls[0]["state"] == {"cash": "301"}
    assert repository.calls[0]["signals"] == [
        {"id": "signal-1", "payload": {"allowed": True}},
        {"id": "signal-2", "payload": {"allowed": False}},
    ]
    assert repository.calls[0]["orders"] == [
        {"id": "order-1", "payload": {"status": "FILLED"}}
    ]
    assert runtime._paper_last_persisted_signals == 2
    assert runtime._paper_persistence_error is None
    assert runtime._paper_last_persisted_at is not None
    assert runtime._paper_last_persistence_ms is not None


async def test_persistence_worker_drains_a_backlog_larger_than_the_old_cap() -> None:
    """A burst deeper than the former 32-batch slice must still land in one write.

    Each round trip to the hosted audit database costs over a second, so a
    drain that stopped at 32 left the rest of a burst queued behind it long
    enough for _enqueue_persistence to overflow and drop the oldest batches.
    """

    backlog = 40
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper", paper_persistence_coalesce_ms=0)
    runtime._paper_persistence_queue = asyncio.Queue()
    repository = _RepositoryStub()
    runtime._paper_repository = repository
    runtime._paper_persistence_error = None
    runtime._paper_last_persisted_at = None
    runtime._paper_last_persistence_ms = None
    runtime._paper_last_persisted_signals = 0
    runtime._persisted_audit_fingerprints = {}
    for index in range(backlog):
        runtime._paper_persistence_queue.put_nowait(
            _PaperPersistenceBatch(
                state={"cash": str(index)},
                signals=({"id": f"signal-{index}", "payload": {"allowed": False}},),
                orders=(),
                positions=(),
                fills=(),
                mirror_state_to_db=True,
            )
        )

    worker = asyncio.create_task(runtime._run_paper_persistence())
    await asyncio.wait_for(runtime._paper_persistence_queue.join(), timeout=1)
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass

    assert len(repository.calls) == 1
    assert len(repository.calls[0]["signals"]) == backlog
    assert repository.calls[0]["state"] == {"cash": str(backlog - 1)}


def test_market_day_is_evaluated_in_each_city_timezone() -> None:
    now = datetime(2026, 8, 16, 2, 31, tzinfo=UTC)
    taipei = ResolutionSpec(
        market_id="taipei",
        station_id="RCSS",
        timezone="Asia/Taipei",
        local_date=date(2026, 8, 16),
        original_rules="rules",
        rules_hash="hash",
    )
    mexico_tomorrow = ResolutionSpec(
        market_id="mexico",
        station_id="MMMX",
        timezone="America/Mexico_City",
        local_date=date(2026, 8, 16),
        original_rules="rules",
        rules_hash="hash",
    )

    assert DiscoveryRuntime._is_market_local_today(taipei, now) is True
    assert DiscoveryRuntime._is_market_local_today(mexico_tomorrow, now) is False


def test_actionable_signal_gets_bounded_timeline_record() -> None:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(
        execution_mode="paper", paper_store_actionable_signal_events=True
    )
    signal = PaperSignal(
        signal_id="signal-at-20-31-19",
        market_id="taipei-34",
        token_id="no-token",
        title="Will the highest temperature in Taipei be 34°C on August 16?",
        city="Taipei",
        target_date=date(2026, 8, 16),
        outcome="No",
        generated_at=datetime(2026, 8, 16, 2, 31, 19, tzinfo=UTC),
        model_probability=Decimal("0.999"),
        ask_price=Decimal("0.97"),
        fair_price=Decimal("0.999"),
        net_edge=Decimal("0.026"),
        expected_value=Decimal("0.026"),
        weather_age_seconds=120,
        observed_extreme=Decimal(32),
        observed_unit="C",
        model_version="test-v1",
        allowed=True,
        reasons=(),
    )

    batch = runtime._paper_persistence_batch((signal,), include_state=False)

    assert batch is not None
    assert {item["id"] for item in batch.signals} == {
        "paper-latest-no-token",
        "paper-event-signal-at-20-31-19",
    }


def test_local_checkpoint_is_never_skipped_by_the_database_throttle() -> None:
    """`state` must stay populated on every portfolio change.

    `_enqueue_persistence` writes the LOCAL checkpoint -- the primary
    crash-recovery source -- only when `batch.state is not None`. Throttling
    `state` itself to slow the 2.78MB database mirror therefore also stopped
    the local file from tracking fills, which would silently lose up to
    `paper_state_db_backup_seconds` of trading state on any restart. Only
    `mirror_state_to_db` may be throttled.
    """

    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(
        execution_mode="paper", paper_state_db_backup_seconds=60
    )
    runtime._persisted_audit_fingerprints = {}
    runtime._paper_state_db_backup_at = datetime.now(UTC)  # mirror NOT due
    runtime._paper = PaperTradingEngine(Settings(execution_mode="paper"))

    class _ForecastStub:
        def usage_snapshot(self) -> dict[str, object]:
            return {}

    runtime._forecast = _ForecastStub()

    batch = runtime._paper_persistence_batch((), include_state=True)

    assert batch is not None
    assert batch.state is not None, "local checkpoint would be skipped"
    assert batch.mirror_state_to_db is False, "database mirror should be throttled"


def test_unchanged_audit_rows_are_not_rewritten_on_every_batch() -> None:
    """A terminal order must not be re-sent once the database already has it.

    Re-sending refreshes `recorded_at` to now(), which made
    `prune_paper_history`'s `recorded_at < before` match nothing -- measured on
    the live database 2026-09-06: 8,330 order rows sharing ONE distinct
    timestamp, 95MB, growing regardless of the configured retention window.
    """

    runtime = object.__new__(DiscoveryRuntime)
    runtime._persisted_audit_fingerprints = {}
    expired = [{"id": "order-1", "payload": {"status": "EXPIRED"}}]

    first = runtime._changed_audit_records("orders", list(expired))
    assert first == expired, "an unseen order must be written"

    runtime._remember_persisted_audit_records(
        _PaperPersistenceBatch(
            state=None, signals=(), orders=tuple(first), positions=(), fills=()
        )
    )

    assert runtime._changed_audit_records("orders", list(expired)) == []

    # The same id with a changed payload is a real update and must go through.
    filled = [{"id": "order-1", "payload": {"status": "FILLED"}}]
    assert runtime._changed_audit_records("orders", list(filled)) == filled


def test_state_blob_is_mirrored_to_the_database_on_a_slow_cadence() -> None:
    """The 2.78MB aggregate blob is a *backup* of the local checkpoint file.

    `_restore_paper` reads the local file first and only falls back to this
    row, yet it used to be rewritten on every batch -- the single reason a
    persistence round trip took 1-6s and the queue overflowed into dropped
    batches.
    """

    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(
        execution_mode="paper", paper_state_db_backup_seconds=60
    )
    runtime._paper_state_db_backup_at = None
    runtime._persisted_audit_fingerprints = {}

    assert runtime._state_db_backup_due() is True

    runtime._remember_persisted_audit_records(
        _PaperPersistenceBatch(
            state={"cash": "300"},
            signals=(),
            orders=(),
            positions=(),
            fills=(),
            mirror_state_to_db=True,
        )
    )

    assert runtime._state_db_backup_due() is False

    runtime._paper_state_db_backup_at = datetime.now(UTC) - timedelta(seconds=61)
    assert runtime._state_db_backup_due() is True


def test_failed_save_leaves_audit_rows_queued_for_the_next_attempt() -> None:
    """Fingerprints are only recorded after a save actually succeeds."""

    runtime = object.__new__(DiscoveryRuntime)
    runtime._persisted_audit_fingerprints = {}
    records = [{"id": "order-1", "payload": {"status": "OPEN"}}]

    assert runtime._changed_audit_records("orders", list(records)) == records
    # No _remember_persisted_audit_records call: the write failed.
    assert runtime._changed_audit_records("orders", list(records)) == records


def test_actionable_signal_event_is_disabled_by_default() -> None:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    signal = PaperSignal(
        signal_id="signal-at-20-31-19",
        market_id="taipei-34",
        token_id="no-token",
        title="Will the highest temperature in Taipei be 34°C on August 16?",
        city="Taipei",
        target_date=date(2026, 8, 16),
        outcome="No",
        generated_at=datetime(2026, 8, 16, 2, 31, 19, tzinfo=UTC),
        model_probability=Decimal("0.999"),
        ask_price=Decimal("0.97"),
        fair_price=Decimal("0.999"),
        net_edge=Decimal("0.026"),
        expected_value=Decimal("0.026"),
        weather_age_seconds=120,
        observed_extreme=Decimal(32),
        observed_unit="C",
        model_version="test-v1",
        allowed=True,
        reasons=(),
    )

    batch = runtime._paper_persistence_batch((signal,), include_state=False)

    assert batch is not None
    assert {item["id"] for item in batch.signals} == {"paper-latest-no-token"}


async def test_weather_refresh_bootstraps_once_then_fetches_incrementally() -> None:
    now = datetime(2026, 8, 20, 4, tzinfo=UTC)

    runtime = _weather_refresh_runtime(now)

    await runtime._refresh_weather(now)
    await runtime._refresh_weather(now)

    assert runtime._weather.calls == [(('KDEN',), 48), (('KDEN',), 2)]
    assert runtime._paper_weather_bootstrap_station_count == 0
    assert runtime._paper_weather_incremental_station_count == 1


class _WeatherRefreshStub:
    name = "test"

    def __init__(self, now: datetime) -> None:
        self._now = now
        self.calls: list[tuple[tuple[str, ...], int]] = []

    async def observations_for_stations(
        self, station_ids: list[str], *, hours: int
    ) -> list[Observation]:
        self.calls.append((tuple(station_ids), hours))
        return [
            Observation(
                station_id=station_id,
                observed_at=self._now,
                received_at=self._now,
                temperature_original=Decimal(25),
                original_unit="C",
                temperature_celsius=Decimal(25),
                source=self.name,
            )
            for station_id in station_ids
        ]


def _weather_refresh_runtime(now: datetime) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._read_model = type(
        "ReadModelStub",
        (),
        {
            "specs": {
                "market": ResolutionSpec(
                    market_id="market",
                    station_id="KDEN",
                    timezone="UTC",
                    local_date=now.date(),
                    original_rules="rules",
                    rules_hash="hash",
                )
            }
        },
    )()
    runtime._weather = _WeatherRefreshStub(now)
    runtime._weather_cache = {}
    runtime._weather_confirmed_at = {}
    runtime._paper_weather_refresh_error = None
    runtime._weather_refreshed_at = None
    runtime._paper = type("PaperStub", (), {"last_weather_at": None})()
    runtime._paper_entry_inputs_revision = 0
    runtime._paper_pending_entry_station_ids = set()
    runtime._paper_cycle_wakeup = asyncio.Event()
    runtime._paper_weather_bootstrap_station_count = 0
    runtime._paper_weather_incremental_station_count = 0
    return runtime


async def test_weather_refresh_still_bootstraps_when_only_a_fast_lane_row_is_cached() -> None:
    """The fast METAR/synoptic loops start alongside the main refresh and drop
    one latest row per station first. That row used to make the station look
    already bootstrapped, so a restarted process fetched only two hours of
    history and lost the day's earlier extreme until the next restart."""

    now = datetime(2026, 8, 20, 4, tzinfo=UTC)
    runtime = _weather_refresh_runtime(now)
    runtime._weather_cache[("KDEN", now)] = Observation(
        station_id="KDEN",
        observed_at=now,
        received_at=now,
        temperature_original=Decimal(25),
        original_unit="C",
        temperature_celsius=Decimal(25),
        source="nws_tgftp_metar",
    )

    await runtime._refresh_weather(now)

    assert runtime._weather.calls == [(("KDEN",), 48)]
    assert runtime._paper_weather_bootstrap_station_count == 1


async def test_weather_refresh_refetches_the_gap_after_a_restored_cache() -> None:
    """A restored snapshot whose newest row for the station is ten hours old
    gets that gap refetched rather than the flat two-hour incremental window."""

    now = datetime(2026, 8, 20, 4, tzinfo=UTC)
    runtime = _weather_refresh_runtime(now)
    stale = now - timedelta(hours=10)
    runtime._weather_cache[("KDEN", stale)] = Observation(
        station_id="KDEN",
        observed_at=stale,
        received_at=stale,
        temperature_original=Decimal(25),
        original_unit="C",
        temperature_celsius=Decimal(25),
        source="test",
    )

    await runtime._refresh_weather(now)

    assert runtime._weather.calls == [(("KDEN",), 12)]
    assert runtime._paper_weather_bootstrap_station_count == 0


async def test_weather_cache_snapshot_round_trips_under_the_age_cutoff(tmp_path) -> None:
    """Restarting no longer wipes the observation history: rows are saved to
    their own file and reloaded, minus anything older than the 54h the ingest
    path would already have pruned."""

    now = datetime(2026, 9, 12, 12, tzinfo=UTC)
    store_path = tmp_path / "weather-cache.json"
    writer = object.__new__(DiscoveryRuntime)
    writer._weather_cache_store = PaperCheckpointStore(str(store_path))
    writer._weather_cache_saved_revision = -1
    writer._weather_cache_last_saved_at = None
    writer._weather_cache_revision = 3
    fresh = now - timedelta(hours=6)
    ancient = now - timedelta(hours=60)
    writer._weather_cache = {
        ("KAUS", fresh): _obs("KAUS", fresh, "24.0", hourly=None),
        ("KAUS", ancient): _obs("KAUS", ancient, "30.0", hourly=True),
    }

    await writer._save_weather_cache()
    assert writer._weather_cache_saved_revision == 3
    assert store_path.exists()
    # Nothing changed since: the periodic task must not rewrite the file.
    written = store_path.stat().st_mtime_ns
    await writer._save_weather_cache()
    assert store_path.stat().st_mtime_ns == written

    reader = object.__new__(DiscoveryRuntime)
    reader._weather_cache_store = PaperCheckpointStore(str(store_path))
    reader._weather_cache = {}
    reader._weather_cache_revision = 0
    reader._weather_cache_saved_revision = -1
    reader._weather_cache_restored_count = 0
    await reader._restore_weather_cache(now)

    assert set(reader._weather_cache) == {("KAUS", fresh)}
    restored = reader._weather_cache[("KAUS", fresh)]
    assert restored.temperature_celsius == Decimal("24.0")
    assert restored.received_at == fresh  # never re-stamped as a fresh arrival
    assert reader._weather_cache_revision == 1
    assert reader._weather_cache_restored_count == 1
    assert reader._weather_cache_saved_revision == 1


async def test_weather_cache_restore_ignores_a_missing_or_broken_snapshot(tmp_path) -> None:
    now = datetime(2026, 9, 12, 12, tzinfo=UTC)
    reader = object.__new__(DiscoveryRuntime)
    reader._weather_cache = {}
    reader._weather_cache_revision = 0
    reader._weather_cache_saved_revision = -1
    reader._weather_cache_restored_count = 0

    reader._weather_cache_store = PaperCheckpointStore(str(tmp_path / "missing.json"))
    await reader._restore_weather_cache(now)
    assert reader._weather_cache == {}

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    reader._weather_cache_store = PaperCheckpointStore(str(broken))
    await reader._restore_weather_cache(now)
    assert reader._weather_cache == {}
    assert reader._weather_cache_revision == 0


def test_actionable_book_promotes_station_into_hot_weather_lane() -> None:
    now = datetime(2026, 8, 20, 19, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="panama-33",
        station_id="MPMG",
        timezone="UTC",
        local_date=now.date(),
        original_rules="rules",
        rules_hash="hash",
    )
    book = LocalOrderBook("no-token")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "no-token",
            "bids": [{"price": "0.85", "size": "50"}],
            "asks": [{"price": "0.86", "size": "50"}],
            "hash": "actionable",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    candidate = type("CandidateStub", (), {"spec": spec, "book": book})()
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._paper_promoted_station_until = {}
    runtime._paper_actionable_station_promotions = 0
    runtime._paper_hot_weather_wakeup = asyncio.Event()
    runtime._paper_candidates = {}
    runtime._read_model = type("ReadModelStub", (), {"specs": {"market": spec}})()

    runtime._promote_actionable_stations([candidate], now)

    assert runtime._paper_hot_weather_wakeup.is_set()
    assert runtime._paper_actionable_station_promotions == 1
    assert runtime._priority_observation_station_ids(now)[0] == "MPMG"


def _forecast_candidate(
    now: datetime,
    *,
    station_id: str,
    ask: str,
    member_maxima: tuple[Decimal, ...],
    forecast_age: timedelta = timedelta(0),
) -> PaperCandidate:
    spec = ResolutionSpec(
        market_id=f"{station_id}-mkt",
        city=station_id,
        station_id=station_id,
        timezone="UTC",
        local_date=now.date(),
        unit="C",
        original_rules="rules",
        rules_hash="hash",
    )
    market = DiscoveredMarket(
        market_id=spec.market_id,
        condition_id="c",
        event_id="e",
        slug="s",
        question=f"Will the highest temperature at {station_id} be 23C or below today?",
        description="rules",
        resolution_source="https://www.weather.gov/wrh/timeseries",
        outcomes=(Outcome(label="Yes", token_id="yes"), Outcome(label="No", token_id="no")),
        restricted=False,
        accepting_orders=True,
        rule_hash="a" * 64,
        status=TradeStatus.NO_TRADE,
    )
    book = LocalOrderBook("no")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "no",
            "bids": [{"price": str(Decimal(ask) - Decimal("0.01")), "size": "50"}],
            "asks": [{"price": ask, "size": "50"}],
            "hash": ask,
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    return PaperCandidate(
        market=market,
        spec=spec,
        represented=QuestionTemperatureRange(
            lower=None, upper=Decimal(23), unit="C", kind="maximum"
        ),
        extrema=StationExtrema(station_id, now.date(), Decimal(19), Decimal(11), now),
        token_id="no",
        book=book,
        forecast=EnsembleExtremeForecast(
            station_id=station_id,
            local_date=now.date(),
            generated_at=now - forecast_age,
            member_maxima_celsius=member_maxima,
            member_minima_celsius=(Decimal(10),) * len(member_maxima),
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def _forecast_promotion_runtime(now: datetime, candidates: list[PaperCandidate]):
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._paper = PaperTradingEngine(Settings(execution_mode="paper"))
    runtime._paper_candidates = {c.token_id + c.spec.station_id: c for c in candidates}
    runtime._paper_promoted_station_until = {}
    runtime._read_model = type(
        "ReadModelStub", (), {"specs": {c.spec.market_id: c.spec for c in candidates}}
    )()
    return runtime


def test_confident_unpriced_forecast_prepositions_the_hot_lane() -> None:
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)
    # Ensemble is ~unanimous that the high stays <=23 (all members 20C) while
    # the book is still mid-range at 0.40 -- an outcome the CLOB has not priced.
    candidate = _forecast_candidate(
        now, station_id="EGLC", ask="0.40", member_maxima=(Decimal(20),) * 182
    )
    runtime = _forecast_promotion_runtime(now, [candidate])

    assert runtime._forecast_hot_station_ids(now) == ["EGLC"]
    assert "EGLC" in runtime._priority_observation_station_ids(now)


def test_forecast_prepositioning_skips_already_priced_and_uncertain_books() -> None:
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)
    already_priced = _forecast_candidate(
        now, station_id="LEMD", ask="0.995", member_maxima=(Decimal(20),) * 182
    )
    model_uncertain = _forecast_candidate(
        now, station_id="LFPB", ask="0.40",
        member_maxima=tuple(Decimal(20 + (i % 12)) for i in range(182)),
    )
    runtime = _forecast_promotion_runtime(now, [already_priced, model_uncertain])

    assert runtime._forecast_hot_station_ids(now) == []


def test_forecast_hot_station_ids_are_ranked_most_confident_first() -> None:
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)
    # All below the 23C strike, but LEMD is unanimous (all 20C) while EGLC has
    # a few members brushing the strike, so LEMD is the more confident signal.
    lemd = _forecast_candidate(
        now, station_id="LEMD", ask="0.40", member_maxima=(Decimal(20),) * 182
    )
    eglc = _forecast_candidate(
        now,
        station_id="EGLC",
        ask="0.40",
        member_maxima=(Decimal(20),) * 170 + (Decimal(24),) * 12,
    )
    runtime = _forecast_promotion_runtime(now, [eglc, lemd])

    assert runtime._forecast_hot_station_ids(now) == ["LEMD", "EGLC"]


def test_forecast_prepositioning_contribution_is_capped_by_budget() -> None:
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)
    # Four forecast-confident stations, each with a mediocre book (ask 0.40).
    confident = [
        _forecast_candidate(
            now, station_id=stid, ask="0.40", member_maxima=(Decimal(20),) * 182
        )
        for stid in ("EGLC", "LEMD", "LFPB", "EDDM")
    ]
    # A forecast-uncertain station whose book is the best of the set (ask near
    # the 0.96 target), so the normal scorer ranks it first.
    strong_book = _forecast_candidate(
        now,
        station_id="KAUS",
        ask="0.95",
        member_maxima=tuple(Decimal(18 + (i % 12)) for i in range(182)),
    )
    candidates = [*confident, strong_book]

    tight = _forecast_promotion_runtime(now, candidates)
    tight._settings = Settings(
        execution_mode="paper",
        paper_forecast_hot_promotion_max_stations=1,
        paper_hot_weather_station_count=3,
    )
    wide = _forecast_promotion_runtime(now, candidates)
    wide._settings = Settings(
        execution_mode="paper",
        paper_forecast_hot_promotion_max_stations=5,
        paper_hot_weather_station_count=3,
    )

    # With a 1-station forecast budget the strong-book station keeps a slot;
    # with a 5-station budget the forecast crowds it out entirely.
    assert "KAUS" in tight._priority_observation_station_ids(now)
    assert "KAUS" not in wide._priority_observation_station_ids(now)


def test_forecast_prepositioning_ignores_a_stale_forecast() -> None:
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)
    candidate = _forecast_candidate(
        now,
        station_id="EGLC",
        ask="0.40",
        member_maxima=(Decimal(20),) * 182,
        forecast_age=timedelta(hours=3),
    )
    runtime = _forecast_promotion_runtime(now, [candidate])

    assert runtime._forecast_hot_station_ids(now) == []


def _contractual_runtime(now: datetime) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._primary_extrema_cache = {}
    runtime._nws_extrema_cache = {}
    runtime._intl_timeseries_extrema_cache = {}
    runtime._twc_weather_cache = {}
    runtime._weather_confirmed_at = {}
    runtime._weather = type("WeatherStub", (), {"name": "noaa_aviation_weather"})()
    runtime._weather_cache = {
        ("RCSS", "obs-1"): Observation(
            station_id="RCSS",
            observed_at=now,
            received_at=now,
            provider_received_at=now,
            temperature_celsius=Decimal(30),
            temperature_original=Decimal(30),
            original_unit="C",
            source="noaa_aviation_weather",
            raw_report="METAR RCSS",
        )
    }
    return runtime


def test_blind_stations_name_the_market_that_cannot_seal() -> None:
    """A station with a live market but no contractual extrema must be named.

    Cache sizes only report how many stations succeeded, so a station whose feed
    failed is indistinguishable from one that simply has no market today. KMIA
    sat in exactly that state for a whole day without /healthz naming it.
    """

    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    covered = ResolutionSpec(
        market_id="ord-noaa",
        station_id="KORD",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=kord",
        original_rules="rules",
        rules_hash="hash",
    )
    # Hourly-only and no NWS rows: _contractual_extrema withholds rather than
    # falling back to the unfiltered METAR cache, so this station is blind.
    blind = ResolutionSpec(
        market_id="mia-noaa",
        station_id="KMIA",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=kmia",
        original_rules="rules",
        rules_hash="hash",
        hourly_data_only=True,
    )
    # Yesterday's market must not count: it is not live today.
    stale = ResolutionSpec(
        market_id="sea-noaa",
        station_id="KSEA",
        timezone="UTC",
        local_date=now.date() - timedelta(days=1),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=ksea",
        original_rules="rules",
        rules_hash="hash",
        hourly_data_only=True,
    )

    runtime = _contractual_runtime(now)
    runtime._read_model = type(
        "ReadModelStub",
        (),
        {"specs": {spec.market_id: spec for spec in (covered, blind, stale)}},
    )()
    runtime._nws_extrema_cache = {
        ("KORD", now.date()): StationExtrema(
            station_id="KORD",
            local_date=now.date(),
            maximum_celsius=Decimal(33),
            minimum_celsius=Decimal(21),
            latest_received_at=now,
            latest_observed_at=now,
            latest_source="noaa_nws",
        )
    }

    assert runtime._stations_without_contractual_extrema(now) == ["KMIA"]


def test_noaa_timeseries_market_uses_noaa_as_its_contractual_source() -> None:
    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="taipei-noaa",
        station_id="RCSS",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=rcss",
        original_rules="rules",
        rules_hash="hash",
    )

    runtime = _contractual_runtime(now)
    secondary = runtime._secondary_extrema_by_source("RCSS", "UTC", now.date())
    extrema = runtime._contractual_extrema(spec, secondary)

    assert extrema is not None
    assert extrema.latest_source == "noaa_aviation_weather"
    assert extrema.maximum_celsius == Decimal(30)

    runtime._settings = Settings(execution_mode="paper", paper_require_contractual_seal=True)
    assert runtime._contractual_extrema(spec, secondary) is None


def test_timeseries_market_prefers_nws_over_metar_when_available() -> None:
    """weather.gov markets should read the feed behind their own resolution page.

    api.weather.gov publishes about every five minutes against the METAR half
    hour, so where it covers the station it must win over the METAR fallback.
    """

    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="ord-noaa",
        station_id="KORD",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=kord",
        original_rules="rules",
        rules_hash="hash",
    )

    runtime = _contractual_runtime(now)
    runtime._weather_cache = {
        ("KORD", "obs-1"): Observation(
            station_id="KORD",
            observed_at=now,
            received_at=now,
            provider_received_at=now,
            temperature_celsius=Decimal(30),
            temperature_original=Decimal(30),
            original_unit="C",
            source="noaa_aviation_weather",
            raw_report="METAR KORD",
        )
    }
    runtime._nws_extrema_cache = {
        ("KORD", now.date()): StationExtrema(
            station_id="KORD",
            local_date=now.date(),
            maximum_celsius=Decimal(33),
            minimum_celsius=Decimal(21),
            latest_received_at=now,
            latest_observed_at=now,
            latest_source="noaa_nws",
        )
    }

    secondary = runtime._secondary_extrema_by_source("KORD", "UTC", now.date())
    extrema = runtime._contractual_extrema(spec, secondary)

    assert extrema is not None
    assert extrema.latest_source == "noaa_nws"
    assert extrema.maximum_celsius == Decimal(33)


def test_timeseries_market_falls_back_to_metar_outside_nws_coverage() -> None:
    """Non-US stations have no api.weather.gov rows, so METAR must still serve."""

    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="taipei-noaa",
        station_id="RCSS",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=rcss",
        original_rules="rules",
        rules_hash="hash",
    )

    runtime = _contractual_runtime(now)
    secondary = runtime._secondary_extrema_by_source("RCSS", "UTC", now.date())
    extrema = runtime._contractual_extrema(spec, secondary)

    assert extrema is not None
    assert extrema.latest_source == "noaa_aviation_weather"


def test_intl_timeseries_market_prefers_the_weather_gov_synoptic_feed() -> None:
    """A non-US weather.gov market must read the Synoptic feed behind that page,
    not silently drop to METAR-only with no contractual confirmation."""

    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="madrid-timeseries",
        station_id="LEMD",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=lemd",
        original_rules="rules",
        rules_hash="hash",
    )

    runtime = _contractual_runtime(now)
    runtime._weather_cache = {
        ("LEMD", "obs-1"): Observation(
            station_id="LEMD",
            observed_at=now,
            received_at=now,
            provider_received_at=now,
            temperature_celsius=Decimal(28),
            temperature_original=Decimal(28),
            original_unit="C",
            source="noaa_aviation_weather",
            raw_report="METAR LEMD",
        )
    }
    runtime._intl_timeseries_extrema_cache = {
        ("LEMD", now.date()): StationExtrema(
            station_id="LEMD",
            local_date=now.date(),
            maximum_celsius=Decimal(35),
            minimum_celsius=Decimal(19),
            latest_received_at=now,
            latest_observed_at=now,
            latest_source="weather_gov_wrh_timeseries",
        )
    }

    secondary = runtime._secondary_extrema_by_source("LEMD", "UTC", now.date())
    extrema = runtime._contractual_extrema(spec, secondary)

    assert extrema is not None
    assert extrema.latest_source == "weather_gov_wrh_timeseries"
    assert extrema.maximum_celsius == Decimal(35)


def test_intl_timeseries_specs_selects_non_us_stations_only() -> None:
    now = datetime(2026, 8, 25, 6, tzinfo=UTC)

    def _spec(market_id: str, station_id: str) -> ResolutionSpec:
        return ResolutionSpec(
            market_id=market_id,
            station_id=station_id,
            timezone="UTC",
            local_date=now.date(),
            resolution_source=(
                f"https://www.weather.gov/wrh/timeseries?site={station_id.lower()}"
            ),
            original_rules="rules",
            rules_hash="hash",
        )

    runtime = _contractual_runtime(now)
    runtime._read_model = type(
        "ReadModelStub",
        (),
        {
            "specs": {
                "madrid": _spec("madrid", "LEMD"),
                "tokyo": _spec("tokyo", "RJTT"),
                "chicago": _spec("chicago", "KORD"),
            }
        },
    )()
    runtime._is_market_local_today = lambda spec, now: True

    stations = {station for station, _, _, _ in runtime._intl_timeseries_specs(now)}
    assert stations == {"LEMD", "RJTT"}


async def test_intl_timeseries_priority_pass_reads_only_hot_stations() -> None:
    """A hot international book must confirm on its contractual feed without
    waiting for the next full sweep, and the priority pass must not prune the
    rest of the cache."""

    now = datetime(2026, 8, 25, 6, tzinfo=UTC)

    def _spec(market_id: str, station_id: str) -> ResolutionSpec:
        return ResolutionSpec(
            market_id=market_id,
            station_id=station_id,
            timezone="UTC",
            local_date=now.date(),
            resolution_source=(
                f"https://www.weather.gov/wrh/timeseries?site={station_id.lower()}"
            ),
            original_rules="rules",
            rules_hash="hash",
        )

    class _TimeseriesStub:
        name = "weather_gov_wrh_timeseries"

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def daily_extrema(
            self, *, station_id: str, timezone: str, local_date: date, hourly_only: bool
        ) -> Any:
            self.calls.append(station_id)
            return type(
                "Extrema",
                (),
                {
                    "maximum_celsius": Decimal(30),
                    "minimum_celsius": Decimal(20),
                    "latest_observed_at": now,
                    "fetched_at": now,
                },
            )()

    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._weather_gov_timeseries = _TimeseriesStub()
    runtime._paper_intl_timeseries_station_count = 0
    runtime._paper_intl_timeseries_priority_station_count = 0
    runtime._paper_intl_timeseries_refresh_error = "prior-sweep-error"
    runtime._paper_intl_timeseries_last_refresh_at = None
    stale = StationExtrema(
        station_id="RJTT",
        local_date=now.date(),
        maximum_celsius=Decimal(25),
        minimum_celsius=Decimal(18),
        latest_received_at=now,
        latest_observed_at=now,
        latest_source="weather_gov_wrh_timeseries",
    )
    runtime._intl_timeseries_extrema_cache = {("RJTT", now.date()): stale}
    runtime._read_model = type(
        "ReadModelStub",
        (),
        {
            "specs": {
                "madrid": _spec("madrid", "LEMD"),
                "tokyo": _spec("tokyo", "RJTT"),
                "chicago": _spec("chicago", "KORD"),
            }
        },
    )()
    runtime._is_market_local_today = lambda spec, now: True
    runtime._priority_observation_station_ids = lambda now: ["LEMD"]

    priority = runtime._priority_intl_timeseries_stations(now)
    assert priority == {"LEMD"}

    await runtime._refresh_intl_timeseries(now, only_stations=priority)

    # Only the hot station was fetched; the other cache entry was left intact
    # (a priority pass never prunes) and the full-sweep health string was not
    # overwritten.
    assert runtime._weather_gov_timeseries.calls == ["LEMD"]
    assert ("LEMD", now.date()) in runtime._intl_timeseries_extrema_cache
    assert runtime._intl_timeseries_extrema_cache[("RJTT", now.date())] is stale
    assert runtime._paper_intl_timeseries_refresh_error == "prior-sweep-error"


async def test_synoptic_refresh_requests_only_us_stations() -> None:
    """The free tier serves US stations only; polling the international ones
    booked a per-station "failure" on every cycle and made the health metric
    read like an outage."""

    now = datetime(2026, 8, 25, 6, tzinfo=UTC)

    def _spec(market_id: str, station_id: str) -> ResolutionSpec:
        return ResolutionSpec(
            market_id=market_id,
            station_id=station_id,
            timezone="UTC",
            local_date=now.date(),
            resolution_source="rules",
            original_rules="rules",
            rules_hash="hash",
        )

    class _SynopticStub:
        def __init__(self) -> None:
            self.calls: list[tuple[str, ...]] = []

        async def latest_observations_for_stations(
            self, station_ids: list[str]
        ) -> list[Observation]:
            self.calls.append(tuple(station_ids))
            return []

    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._synoptic_weather = _SynopticStub()
    runtime._paper_synoptic_station_count = 0
    runtime._paper_synoptic_covered_station_count = 0
    runtime._paper_synoptic_refresh_error = "stale"
    runtime._ingest_weather_observations = lambda observations, now: (False, set())
    runtime._read_model = type(
        "ReadModelStub",
        (),
        {
            "specs": {
                "chicago": _spec("chicago", "KORD"),
                "denver": _spec("denver", "KDEN"),
                "madrid": _spec("madrid", "LEMD"),
                "tokyo": _spec("tokyo", "RJTT"),
            }
        },
    )()
    runtime._is_market_local_today = lambda spec, now: True

    await runtime._refresh_synoptic_weather(now)

    assert runtime._synoptic_weather.calls == [("KDEN", "KORD")]
    assert runtime._paper_synoptic_station_count == 2
    assert runtime._paper_synoptic_refresh_error is None


def test_wunderground_market_still_requires_the_wunderground_table() -> None:
    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="taipei-wu",
        station_id="RCSS",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.wunderground.com/history/daily/tw/taipei/RCSS",
        original_rules="rules",
        rules_hash="hash",
    )

    # NOAA observations are cached, but they must not stand in for the
    # contractual Wunderground table this market names.
    runtime = _contractual_runtime(now)
    secondary = runtime._secondary_extrema_by_source("RCSS", "UTC", now.date())
    assert runtime._contractual_extrema(spec, secondary) is None


class _AwcStub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def observations_for_stations(
        self, station_ids: list[str], *, hours: int
    ) -> list[Observation]:
        self.calls.append(tuple(station_ids))
        return []


def _hot_lane_runtime(fast: object | None) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._fast_weather = fast
    runtime._weather = _AwcStub()
    return runtime


async def test_hot_lane_reads_the_fast_source_before_the_slower_api() -> None:
    class FastStub:
        def __init__(self) -> None:
            self.calls: list[tuple[str, ...]] = []

        async def latest_observations_for_stations(
            self, station_ids: list[str]
        ) -> list[Observation]:
            self.calls.append(tuple(station_ids))
            return []

    fast = FastStub()
    runtime = _hot_lane_runtime(fast)

    await runtime._hot_weather_observations(["KMIA"])

    # The 3s priority loop is the most latency-critical path in the bot, so it
    # must not sit on the slower of two configured sources.
    assert fast.calls == [("KMIA",)]
    assert runtime._weather.calls == []


async def test_hot_lane_falls_back_when_the_fast_source_fails() -> None:
    class FailingFast:
        async def latest_observations_for_stations(
            self, station_ids: list[str]
        ) -> list[Observation]:
            raise WeatherProviderError("down")

    runtime = _hot_lane_runtime(FailingFast())

    await runtime._hot_weather_observations(["KMIA"])

    # A fast-lane outage may cost this loop latency, never the loop itself.
    assert runtime._weather.calls == [("KMIA",)]


def test_primary_source_stopwatch_window_stays_bounded() -> None:
    samples: list[float] = []
    for value in range(250):
        DiscoveryRuntime._record_primary_sample(samples, float(value))

    # The trader runs for days; an unbounded sample list would leak, and old
    # samples would drag the averages away from current health.
    assert len(samples) == 200
    assert samples[0] == 50.0
    assert samples[-1] == 249.0
    assert _average(samples) == 149.5
    assert _average([]) is None


def test_confirmation_marks_only_wunderground_contracted_stations() -> None:
    """A changed NOAA-timeseries station must never be parked here.

    _refresh_primary_sources only ever fetches the Wunderground-page source,
    so marking a NOAA-timeseries station here left it permanently pending:
    never fetched, never popped, and inflating paper_primary_source_pending_
    confirmations with stations that were never going to move through it.
    NOAA-timeseries markets are confirmed through the METAR itself instead.
    """

    now = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._primary_source_full_refreshed_at = now - timedelta(minutes=1)
    runtime._primary_source_retry_until = {}
    runtime._primary_source_marked_at = {}
    runtime._weather_cache = {}
    runtime._weather_confirmed_at = {}
    runtime._read_model = type(
        "ReadModelStub",
        (),
        {
            "specs": {
                "wu-market": ResolutionSpec(
                    market_id="wu-market",
                    station_id="RCSS",
                    timezone="UTC",
                    local_date=now.date(),
                    resolution_source="https://www.wunderground.com/history/daily/tw/taipei/RCSS",
                    original_rules="rules",
                    rules_hash="hash",
                ),
                "noaa-market": ResolutionSpec(
                    market_id="noaa-market",
                    station_id="KMIA",
                    timezone="UTC",
                    local_date=now.date(),
                    resolution_source="https://www.weather.gov/wrh/timeseries?site=kmia",
                    original_rules="rules",
                    rules_hash="hash",
                ),
            }
        },
    )()

    def observation(station_id: str) -> Observation:
        return Observation(
            station_id=station_id,
            observed_at=now,
            received_at=now,
            temperature_celsius=Decimal(30),
            temperature_original=Decimal(30),
            original_unit="C",
            source="nws_tgftp_metar",
        )

    runtime._ingest_weather_observations([observation("RCSS"), observation("KMIA")], now)

    assert "RCSS" in runtime._primary_source_marked_at
    assert "RCSS" in runtime._primary_source_retry_until
    assert "KMIA" not in runtime._primary_source_marked_at
    assert "KMIA" not in runtime._primary_source_retry_until


def test_extrema_is_memoised_but_invalidates_when_observations_change() -> None:
    """`_extrema` runs once per live market each cycle over the whole 54h cache.

    The result is memoised per (station, timezone, date) and the station index
    is built lazily, both keyed to `_weather_cache_revision`; a new observation
    must bump that revision so the next read reflects the fresh extreme rather
    than a stale cached one.
    """

    now = datetime(2026, 8, 28, 18, 0, tzinfo=UTC)
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._primary_source_full_refreshed_at = None
    runtime._primary_source_retry_until = {}
    runtime._primary_source_marked_at = {}
    runtime._weather_cache = {}
    runtime._weather_confirmed_at = {}

    def observation(celsius: int, minute: int) -> Observation:
        stamp = now.replace(minute=minute)
        return Observation(
            station_id="KDAL",
            observed_at=stamp,
            received_at=stamp,
            temperature_celsius=Decimal(celsius),
            temperature_original=Decimal(celsius),
            original_unit="C",
            source="nws_tgftp_metar",
        )

    runtime._ingest_weather_observations([observation(30, 0), observation(31, 15)], now)
    first = runtime._extrema("KDAL", "UTC", now.date())
    assert first is not None
    assert first.maximum_celsius == Decimal(31)
    # Same object served from the memo on a second call within the revision.
    assert runtime._extrema("KDAL", "UTC", now.date()) is first

    runtime._ingest_weather_observations([observation(34, 30)], now)
    refreshed = runtime._extrema("KDAL", "UTC", now.date())
    assert refreshed is not None
    assert refreshed.maximum_celsius == Decimal(34)
    assert refreshed is not first


@pytest.mark.asyncio
async def test_discovery_loop_abandons_a_refresh_that_never_returns() -> None:
    """A parked refresh must not freeze the market universe forever.

    The per-request HTTP timeout does not bound the cycle as a whole, so a
    single await that never completes leaves ``last_success_at`` frozen with no
    error raised. The loop has to reclaim the cycle on its own.
    """

    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(
        execution_mode="paper",
        discovery_refresh_timeout_seconds=0.05,
        discovery_interval_seconds=60,
    )
    runtime.last_error = None
    started = asyncio.Event()

    async def never_returns() -> int:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    runtime.refresh = never_returns
    task = asyncio.create_task(runtime._run())
    await asyncio.wait_for(started.wait(), timeout=1)
    # The loop reaches its inter-cycle sleep only by abandoning the refresh.
    for _ in range(200):
        await asyncio.sleep(0.01)
        if runtime.last_error is not None:
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert runtime.last_error == "discovery_refresh_timeout"


def test_paginate_telegram_blocks_never_splits_one_entry() -> None:
    """Pagination must respect Telegram's 4096-unit hard cap per message.

    A dozen open positions in the real /posiciones format measured 6,755
    characters -- 65% over the limit -- and Telegram rejects the whole
    message rather than truncating it, which is why the command went silent.
    """

    from weather_trader.runtime import _paginate_telegram_blocks

    header = ["HEADER", "----"]
    long_line = "x" * 400
    blocks = [[f"entry {i}", long_line, "===="] for i in range(20)]

    pages = _paginate_telegram_blocks(header, blocks)

    assert len(pages) > 1
    for page in pages:
        assert len(page) <= 4096
        assert page.startswith("HEADER")
    # Every entry marker survives exactly once, in exactly one page.
    for i in range(20):
        marker = f"entry {i}\n"
        assert sum(marker in page for page in pages) == 1


def test_paginate_telegram_blocks_stays_single_message_when_short() -> None:
    from weather_trader.runtime import _paginate_telegram_blocks

    header = ["HEADER"]
    blocks = [["short entry"] for _ in range(5)]

    pages = _paginate_telegram_blocks(header, blocks)

    assert len(pages) == 1


class _StubReadModel:
    def __init__(self) -> None:
        self.specs: dict[str, ResolutionSpec] = {}
        self.markets: dict[str, object] = {}


class _StubPaperEngine:
    def __init__(self, positions: dict[str, PaperPosition]) -> None:
        self.positions = positions
        self.orders: dict[str, object] = {}
        self.closed_trades: tuple[object, ...] = ()


def _open_position(index: int, now: datetime) -> PaperPosition:
    return PaperPosition(
        position_id=f"pos-{index}",
        market_id=f"market-{index}",
        token_id=f"token-{index}",
        title=f"Will the highest temperature in City{index} be 30°C on August 30?",
        city=f"City{index}",
        target_date=date(2026, 8, 30),
        outcome="No",
        opened_at=now - timedelta(minutes=10),
        shares=Decimal("10.5"),
        average_entry=Decimal("0.97"),
        cost_basis=Decimal("10.19"),
        mark_price=Decimal("0.96"),
        unrealized_pnl=Decimal("-0.10"),
        best_bid=Decimal("0.96"),
        best_ask=Decimal("0.98"),
    )


@pytest.mark.asyncio
async def test_positions_command_splits_into_multiple_messages_when_many_open() -> None:
    """The real regression: many open positions must never go silent.

    Before pagination, /posiciones built one oversized string and Telegram's
    sendMessage rejected it outright -- the operator saw nothing at all.
    """

    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._read_model = _StubReadModel()
    runtime._paper = _StubPaperEngine(
        {f"pos-{i}": _open_position(i, now) for i in range(14)}
    )

    reply = await runtime._handle_telegram_command("/posiciones")

    assert isinstance(reply, list)
    assert len(reply) > 1
    for page in reply:
        assert len(page) <= 4096
    combined = "\n".join(reply)
    for i in range(14):
        assert f"City{i}" in combined


def _obs(station: str, when: datetime, celsius: str, *, hourly: bool | None) -> Observation:
    return Observation(
        station_id=station,
        observed_at=when,
        received_at=when,
        provider_received_at=when,
        temperature_original=Decimal(celsius),
        original_unit="C",
        temperature_celsius=Decimal(celsius),
        source="noaa_nws",
        hourly_report=hourly,
    )


def test_extrema_from_observations_drops_five_minute_rows_when_hourly_only() -> None:
    """The Austin 2026-08-31 shape: api.weather.gov streams the whole
    five-minute ASOS record and only the scheduled report carries a METAR."""

    runtime = object.__new__(DiscoveryRuntime)
    day = date(2026, 8, 31)
    rows = [
        _obs("KAUS", datetime(2026, 8, 31, 20, 45, tzinfo=UTC), "38.0", hourly=False),
        _obs("KAUS", datetime(2026, 8, 31, 20, 53, tzinfo=UTC), "37.2", hourly=True),
        _obs("KAUS", datetime(2026, 8, 31, 21, 0, tzinfo=UTC), "38.0", hourly=False),
    ]

    every_row = runtime._extrema_from_observations(rows, "KAUS", "UTC", day)
    hourly = runtime._extrema_from_observations(
        rows, "KAUS", "UTC", day, hourly_only=True
    )

    assert every_row is not None and every_row.maximum_celsius == Decimal("38.0")
    assert hourly is not None and hourly.maximum_celsius == Decimal("37.2")


def test_extrema_from_observations_returns_nothing_without_a_scheduled_report() -> None:
    runtime = object.__new__(DiscoveryRuntime)
    rows = [
        _obs("KAUS", datetime(2026, 8, 31, 20, 45, tzinfo=UTC), "38.0", hourly=False),
        # An unknown flag must not be treated as hourly.
        _obs("KAUS", datetime(2026, 8, 31, 20, 50, tzinfo=UTC), "38.0", hourly=None),
    ]

    assert (
        runtime._extrema_from_observations(
            rows, "KAUS", "UTC", date(2026, 8, 31), hourly_only=True
        )
        is None
    )


def test_blended_extrema_drops_interim_rows_for_hourly_only_markets() -> None:
    """KLGA 2026-09-12: every METAR of the day read 19.4C but a 06:10Z
    five-minute synoptic row read 19C, so the blended secondary extreme sat
    0.4C under the hourly-filtered NWS primary and the zero-tolerance
    disagreement veto held the market for hours. An hourly-view market must
    be judged from the official rows only, exactly like its primary."""

    runtime = object.__new__(DiscoveryRuntime)
    day = date(2026, 9, 12)
    metar = _obs("KLGA", datetime(2026, 9, 12, 9, 51, tzinfo=UTC), "19.4", hourly=True)
    interim = _obs("KLGA", datetime(2026, 9, 12, 6, 10, tzinfo=UTC), "19.0", hourly=None)
    runtime._weather_cache = {
        ("KLGA", metar.observed_at): metar,
        ("KLGA", interim.observed_at): interim,
    }
    runtime._weather_cache_revision = 1

    blended = runtime._extrema("KLGA", "UTC", day)
    hourly = runtime._extrema("KLGA", "UTC", day, hourly_only=True)

    assert blended is not None and blended.minimum_celsius == Decimal("19.0")
    assert hourly is not None and hourly.minimum_celsius == Decimal("19.4")
    # The memo keys the flag too; the two answers must not overwrite each other.
    assert runtime._extrema("KLGA", "UTC", day) is blended
    assert runtime._extrema("KLGA", "UTC", day, hourly_only=True) is hourly

    # No official row yet for the day: fail closed, never fall back to interim rows.
    runtime._weather_cache = {("KLGA", interim.observed_at): interim}
    runtime._weather_cache_revision = 2
    assert runtime._extrema("KLGA", "UTC", day, hourly_only=True) is None
    assert runtime._extrema("KLGA", "UTC", day) is not None

    # Extremes follow the contract's rows; the current reading and its
    # freshness follow the newest row of any feed.
    fresh = _obs("KLGA", datetime(2026, 9, 12, 10, 20, tzinfo=UTC), "20.0", hourly=None)
    runtime._weather_cache = {
        ("KLGA", metar.observed_at): metar,
        ("KLGA", interim.observed_at): interim,
        ("KLGA", fresh.observed_at): fresh,
    }
    runtime._weather_cache_revision = 3
    hourly = runtime._extrema("KLGA", "UTC", day, hourly_only=True)
    assert hourly is not None
    assert hourly.minimum_celsius == Decimal("19.4")
    assert hourly.maximum_celsius == Decimal("19.4")
    assert hourly.latest_temperature_celsius == Decimal("20.0")
    assert hourly.latest_observed_at == fresh.observed_at


def test_hourly_only_market_never_falls_back_to_the_unfiltered_metar_cache() -> None:
    now = datetime(2026, 8, 25, 6, tzinfo=UTC)
    spec = ResolutionSpec(
        market_id="austin-hourly",
        station_id="RCSS",
        timezone="UTC",
        local_date=now.date(),
        resolution_source="https://www.weather.gov/wrh/timeseries?site=rcss",
        hourly_data_only=True,
        original_rules="rules",
        rules_hash="hash",
    )

    runtime = _contractual_runtime(now)
    secondary = runtime._secondary_extrema_by_source("RCSS", "UTC", now.date())

    # The METAR cache has a reading, but it is not the hourly view this market
    # settles on, so the contract yields nothing and the engine fails closed.
    assert secondary
    assert runtime._contractual_extrema(spec, secondary) is None

    # The same spec without the clause still uses the METAR fallback.
    assert (
        runtime._contractual_extrema(
            spec.model_copy(update={"hourly_data_only": False}), secondary
        )
        is not None
    )


async def test_recent_history_groups_completed_local_days_and_drops_today() -> None:
    """The week of completed daily extremes is built per station in its own
    local time, newest first, and never includes the running day."""

    now = datetime(2026, 9, 12, 16, tzinfo=UTC)  # 11:00 in America/Panama
    runtime = _weather_refresh_runtime(now)
    runtime._settings = Settings(
        execution_mode="paper", paper_probabilistic_recent_history_days=7
    )
    runtime._read_model.specs["market"] = ResolutionSpec(
        market_id="market",
        station_id="MPMG",
        timezone="America/Panama",
        local_date=now.date(),
        original_rules="rules",
        rules_hash="hash",
    )
    runtime._recent_extremes_cache = {}
    runtime._recent_history_refreshed_at = None
    runtime._recent_history_refresh_error = None

    class Archive(_WeatherRefreshStub):
        async def observations_for_stations(self, station_ids, *, hours):
            self.calls.append((tuple(station_ids), hours))
            rows = []
            # 2026-09-08 local: 34C at 19:00Z (14:00 local); 2026-09-11: 32C;
            # today (12th) 31C at 16:00Z must be excluded; and a 04:00Z row on
            # the 12th is still the 11th locally (23:00) so it belongs there.
            for when, temp in (
                (datetime(2026, 9, 8, 19, tzinfo=UTC), "34"),
                (datetime(2026, 9, 8, 9, tzinfo=UTC), "26"),
                (datetime(2026, 9, 11, 19, tzinfo=UTC), "32"),
                (datetime(2026, 9, 12, 4, tzinfo=UTC), "27"),
                (datetime(2026, 9, 12, 16, tzinfo=UTC), "31"),
            ):
                rows.append(_obs("MPMG", when, temp, hourly=True))
            return rows

    runtime._weather = Archive(now)

    await runtime._refresh_recent_history(now)

    assert runtime._weather.calls == [(("MPMG",), 8 * 24)]
    assert runtime._recent_extremes_cache["MPMG"] == (
        (date(2026, 9, 11), Decimal(32), Decimal(27)),
        (date(2026, 9, 8), Decimal(34), Decimal(26)),
    )
    assert runtime._recent_history_refreshed_at == now
