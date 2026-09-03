"""Shutdown must be bounded by construction.

systemd allows TimeoutStopSec=30 and then SIGKILLs the service. That has
happened in production, and a SIGKILL discards whatever the persistence queue
still holds. These tests pin the property that matters: no single wedged
component can consume the whole shutdown window.
"""

from __future__ import annotations

import asyncio
import logging
from time import perf_counter

import pytest

from weather_trader.runtime import DiscoveryRuntime


class _FakeClient:
    def __init__(self, *, fail: bool = False, hang: bool = False) -> None:
        self.closed = False
        self._fail = fail
        self._hang = hang

    async def aclose(self) -> None:
        if self._hang:
            await asyncio.sleep(3600)
        if self._fail:
            raise RuntimeError("close failed")
        self.closed = True

    # The telegram notifier and the database expose different close verbs.
    stop = aclose
    close = aclose


async def test_cancel_tasks_returns_when_a_task_honours_cancellation() -> None:
    async def well_behaved() -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(well_behaved(), name="well-behaved")
    await DiscoveryRuntime._cancel_tasks([task], phase="test", timeout=5.0)

    assert task.cancelled()


async def test_cancel_tasks_abandons_a_task_that_ignores_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The exact shape that produced the production SIGKILL."""

    release = asyncio.Event()
    running = asyncio.Event()

    async def stubborn() -> None:
        running.set()
        while not release.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                # Swallow the cancellation the way a wedged close handshake
                # effectively does.
                pass

    task = asyncio.create_task(stubborn(), name="stubborn-stream")
    # Let it reach a suspension point first. Cancelling a task that has never
    # been stepped is a different code path in asyncio and would not reproduce
    # the production shape.
    await running.wait()
    started = perf_counter()
    with caplog.at_level(logging.ERROR):
        await DiscoveryRuntime._cancel_tasks([task], phase="market streams", timeout=0.2)
    elapsed = perf_counter() - started

    # Bounded: without the budget this await never returns at all.
    assert elapsed < 3.0
    assert not task.done()
    # And the straggler is named, so the next occurrence is diagnosable
    # instead of a silent kill.
    assert "market streams" in caplog.text
    assert "stubborn-stream" in caplog.text

    release.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_cancel_tasks_accepts_an_empty_group() -> None:
    await DiscoveryRuntime._cancel_tasks([], phase="test", timeout=0.1)


async def test_close_clients_closes_every_client() -> None:
    runtime = object.__new__(DiscoveryRuntime)
    clients = {name: _FakeClient() for name in ("telegram", "client", "clob")}
    runtime._telegram = clients["telegram"]  # type: ignore[assignment]
    runtime._client = clients["client"]  # type: ignore[assignment]
    runtime._clob = clients["clob"]  # type: ignore[assignment]
    runtime._weather = _FakeClient()  # type: ignore[assignment]
    runtime._primary_weather = _FakeClient()  # type: ignore[assignment]
    runtime._source_verifier = _FakeClient()  # type: ignore[assignment]
    runtime._forecast = _FakeClient()  # type: ignore[assignment]
    runtime._database = _FakeClient()  # type: ignore[assignment]
    for name in (
        "_fast_weather",
        "_twc_weather",
        "_synoptic_weather",
        "_checkwx_corroboration",
        "_nws_weather",
        "_weather_gov_timeseries",
    ):
        setattr(runtime, name, None)

    await runtime._close_clients()

    assert all(client.closed for client in clients.values())


async def test_close_clients_survives_one_failing_and_one_hanging_client(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One unresponsive endpoint must not starve the others."""

    runtime = object.__new__(DiscoveryRuntime)
    healthy = _FakeClient()
    runtime._telegram = _FakeClient(hang=True)  # type: ignore[assignment]
    runtime._client = _FakeClient(fail=True)  # type: ignore[assignment]
    runtime._clob = healthy  # type: ignore[assignment]
    runtime._weather = _FakeClient()  # type: ignore[assignment]
    runtime._primary_weather = _FakeClient()  # type: ignore[assignment]
    runtime._source_verifier = _FakeClient()  # type: ignore[assignment]
    runtime._forecast = _FakeClient()  # type: ignore[assignment]
    runtime._database = _FakeClient()  # type: ignore[assignment]
    for name in (
        "_fast_weather",
        "_twc_weather",
        "_synoptic_weather",
        "_checkwx_corroboration",
        "_nws_weather",
        "_weather_gov_timeseries",
    ):
        setattr(runtime, name, None)

    started = perf_counter()
    with caplog.at_level(logging.WARNING):
        await runtime._close_clients()
    elapsed = perf_counter() - started

    # The hanging client is bounded by the phase budget, not by its own patience.
    assert elapsed < 8.0
    assert healthy.closed
    assert "weather-shutdown-close-gamma" in caplog.text
    assert "weather-shutdown-close-telegram" in caplog.text
