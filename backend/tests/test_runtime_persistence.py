import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from weather_trader.config import Settings
from weather_trader.domain.models import Observation, ResolutionSpec
from weather_trader.paper import PaperSignal
from weather_trader.runtime import DiscoveryRuntime, _PaperPersistenceBatch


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
    runtime._paper_persistence_queue.put_nowait(
        _PaperPersistenceBatch(
            state={"cash": "300"},
            signals=({"id": "signal-1", "payload": {"allowed": False}},),
            orders=(),
            positions=(),
            fills=(),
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

    class WeatherStub:
        def __init__(self) -> None:
            self.calls: list[tuple[tuple[str, ...], int]] = []

        async def observations_for_stations(
            self, station_ids: list[str], *, hours: int
        ) -> list[Observation]:
            self.calls.append((tuple(station_ids), hours))
            return [
                Observation(
                    station_id=station_id,
                    observed_at=now,
                    received_at=now,
                    temperature_original=Decimal(25),
                    original_unit="C",
                    temperature_celsius=Decimal(25),
                    source="test",
                )
                for station_id in station_ids
            ]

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
    runtime._weather = WeatherStub()
    runtime._weather_cache = {}
    runtime._paper_weather_refresh_error = None
    runtime._weather_refreshed_at = None
    runtime._paper = type("PaperStub", (), {"last_weather_at": None})()
    runtime._paper_entry_inputs_revision = 0
    runtime._paper_pending_entry_station_ids = set()
    runtime._paper_cycle_wakeup = asyncio.Event()
    runtime._paper_weather_bootstrap_station_count = 0
    runtime._paper_weather_incremental_station_count = 0

    await runtime._refresh_weather(now)
    await runtime._refresh_weather(now)

    assert runtime._weather.calls == [(('KDEN',), 48), (('KDEN',), 2)]
    assert runtime._paper_weather_bootstrap_station_count == 0
    assert runtime._paper_weather_incremental_station_count == 1
