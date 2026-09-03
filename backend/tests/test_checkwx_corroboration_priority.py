"""The CheckWX corroboration loop should keep a full sweep of every booked
station AND, between sweeps, re-poll only the hot stations at the priority
cadence -- so a live international book gets its independent second read
refreshed in seconds without spending a full-universe request every tick.
"""

import contextlib

import pytest

from weather_trader.config import Settings
from weather_trader.runtime import DiscoveryRuntime


class _StopLoop(Exception):
    pass


class _CheckwxStub:
    station_limit = 25
    daily_request_budget = 230_000

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def requests_per_refresh(self, station_count: int) -> int:
        return max(1, -(-station_count // self.station_limit))

    async def latest_observations_for_stations(self, station_ids):
        self.calls.append(list(station_ids))
        return []


def _runtime(stub: _CheckwxStub, **overrides) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper", **overrides)
    runtime._checkwx_corroboration = stub
    runtime._checkwx_corroboration_refreshed_at = None
    runtime._checkwx_corroboration_full_refreshed_at = None
    runtime._paper_checkwx_corroboration_refresh_error = None
    runtime._paper_checkwx_corroboration_station_count = 0
    runtime._paper_checkwx_corroboration_covered_station_count = 0
    runtime._paper_checkwx_corroboration_effective_interval_seconds = None
    runtime._paper_checkwx_corroboration_priority_station_count = 0
    runtime._active_observation_station_ids = lambda now: [
        f"K{i:03d}" for i in range(30)
    ]
    runtime._priority_observation_station_ids = lambda now, limit=None: ["K000", "K001"]
    runtime._ingest_weather_observations = lambda observations, now: None
    return runtime


async def _run_n_iterations(runtime: DiscoveryRuntime, n: int, monkeypatch) -> None:
    ticks = {"n": 0}

    async def fake_sleep(_seconds: float) -> None:
        ticks["n"] += 1
        if ticks["n"] >= n:
            raise _StopLoop

    monkeypatch.setattr("weather_trader.runtime.asyncio.sleep", fake_sleep)
    with contextlib.suppress(_StopLoop):
        await runtime._run_checkwx_corroboration()


async def test_priority_disabled_runs_only_full_sweeps(monkeypatch) -> None:
    stub = _CheckwxStub()
    runtime = _runtime(
        stub,
        checkwx_corroboration_refresh_seconds=5,
        checkwx_corroboration_priority_refresh_seconds=0,
    )
    await _run_n_iterations(runtime, 4, monkeypatch)

    assert len(stub.calls) >= 3
    assert all(len(c) == 30 for c in stub.calls)
    assert runtime._paper_checkwx_corroboration_effective_interval_seconds == 5.0


async def test_full_sweep_once_then_priority_only_reads(monkeypatch) -> None:
    stub = _CheckwxStub()
    runtime = _runtime(
        stub,
        checkwx_corroboration_refresh_seconds=900,
        checkwx_corroboration_priority_refresh_seconds=2,
    )
    await _run_n_iterations(runtime, 5, monkeypatch)

    assert len(stub.calls) >= 4
    # First tick: full sweep of all 30 booked stations.
    assert len(stub.calls[0]) == 30
    # Every later tick before the 900s sweep is due: only the 2 hot stations.
    assert all(len(c) == 2 for c in stub.calls[1:])
    assert runtime._paper_checkwx_corroboration_priority_station_count == 2
    assert runtime._paper_checkwx_corroboration_station_count == 30
    # The loop ticks at the priority cadence between sweeps.
    assert runtime._paper_checkwx_corroboration_effective_interval_seconds == 2.0


def test_config_accepts_fast_checkwx_cadences() -> None:
    s = Settings(
        execution_mode="paper",
        checkwx_corroboration_refresh_seconds=5,
        checkwx_corroboration_priority_refresh_seconds=2,
    )
    assert s.checkwx_corroboration_refresh_seconds == 5
    assert s.checkwx_corroboration_priority_refresh_seconds == 2
    with pytest.raises(ValueError):
        Settings(execution_mode="paper", checkwx_corroboration_refresh_seconds=1)
