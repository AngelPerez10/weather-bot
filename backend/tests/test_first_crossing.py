import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from unittest.mock import AsyncMock

from paper_engine_helpers import _candidate, _verified_contract

from weather_trader.analysis.race_log import RaceLog
from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.domain.models import Observation
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.weather import AviationWeatherProvider

NOW = datetime(2026, 8, 7, 20, tzinfo=UTC)
AWC = AviationWeatherProvider.name
OFFICIAL = "https://aviationweather.gov/api/data/metar?ids=LFPB&format=raw"


def _row(minutes, temp, *, kind="METAR", source=AWC, received=NOW):
    return Observation(
        station_id="LFPB",
        observed_at=NOW - timedelta(minutes=minutes),
        received_at=received,
        temperature_celsius=D(temp),
        temperature_original=D(temp),
        original_unit="C",
        source=source,
        report_type=kind,
        raw_report=f"LFPB 071951Z 18008KT {temp}/06 RMK AO2 T0{temp}00056",
        provider_received_at=received - timedelta(seconds=1),
    )


def _runtime(tmp_path, rows):
    runtime = DiscoveryRuntime(
        Settings(
            database_enabled=False,
            execution_mode="paper",
        ),
        ReadModel(),
    )
    candidate = _verified_contract(_candidate(NOW, ".94", ".95", ask_size="40"))
    contract = candidate.spec.model_copy(
        update={
            "routine_metar_only": True,
            "resolution_source": OFFICIAL,
        }
    )
    runtime._read_model.replace([(candidate.market, contract)])
    runtime._ingest_weather_observations(rows, NOW)
    candidate.book.received_at_ms = candidate.book.validated_at_ms = int(NOW.timestamp() * 1000)
    runtime._book_cache["no"] = candidate.book
    runtime._race_log = RaceLog(
        tmp_path / "race.jsonl",
        correction_buffer=D("0.5"),
        started_at=NOW - timedelta(minutes=10),
        defer_writes=True,
    )
    return runtime


async def test_old_cross_then_fresh_row_is_history_even_with_a_fresh_book(tmp_path):
    runtime = _runtime(tmp_path, [_row(1, 27), _row(120, 25)])
    try:
        current = NOW - timedelta(minutes=1)
        runtime._observe_race({"LFPB": {current}}, NOW)
        runtime._observe_race({"LFPB": {current}}, NOW)
        assert runtime._race_log.recorded == 0
        assert runtime._race_log.historical == 1
        assert not runtime._race_log.path.exists()
    finally:
        await runtime._close_clients()


async def test_first_crossing_uses_contract_receipt_even_if_fast_feed_was_first(tmp_path):
    fast = _row(5, 25, source="nws_tgftp_metar", received=NOW - timedelta(minutes=2))
    confirmed = _row(5, 25)
    other = _row(1, 26)
    runtime = _runtime(
        tmp_path,
        [
            _row(60, 21),
            _row(30, 26, kind="SPECI"),
            fast,
            other,
            confirmed,
        ],
    )
    try:
        arrivals = {"LFPB": {confirmed.observed_at, other.observed_at}}
        runtime._observe_race(arrivals, NOW)
        runtime._observe_race(arrivals, NOW)
        await runtime._race_log.flush()
        sample = json.loads(runtime._race_log.path.read_text(encoding="utf-8"))
        assert runtime._race_log.recorded == 1
        assert sample["contract_decided"] is True and sample["source"] == AWC
        assert sample["observed_at"] == confirmed.observed_at.isoformat()
        assert sample["received_at"] == confirmed.received_at.isoformat()
        assert sample["provider_received_at"] == confirmed.provider_received_at.isoformat()
        assert sample["best_ask"] == "0.95" and sample["side"] == "No"
        assert sample["liquidity"] == "visible_depth"
    finally:
        await runtime._close_clients()


async def test_fresh_pre_restart_crossing_is_never_recounted(tmp_path):
    old = _row(11, 25)
    runtime = _runtime(tmp_path, [old])
    try:
        runtime._observe_race({"LFPB": {old.observed_at}}, NOW)
        assert runtime._race_log.historical == 1
        assert runtime._race_log.recorded == 0
    finally:
        await runtime._close_clients()


async def test_secondary_notice_requests_awc_and_is_not_a_decision(tmp_path):
    fast = _row(5, 25, source="nws_tgftp_metar")
    runtime = _runtime(tmp_path, [fast])
    try:
        runtime._weather_refreshed_at = NOW
        runtime._observe_race({"LFPB": {fast.observed_at}}, NOW)
        assert not runtime._race_log.recorded
        assert runtime._pending_official == {"LFPB": fast.observed_at}
        runtime._weather.observations_for_stations = AsyncMock(return_value=[_row(5, 25)])
        await runtime._follow_up_official(NOW)
        runtime._weather.observations_for_stations.assert_awaited_once_with(["LFPB"], hours=2)
        assert not runtime._pending_official
        assert runtime._paper_cycle_wakeup.is_set()
    finally:
        await runtime._close_clients()
