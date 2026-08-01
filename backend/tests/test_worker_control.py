from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.strategy import CycleResult
from snipe_bot.worker import Worker


@pytest.mark.asyncio
async def test_worker_start_pause_toggles_status(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(poll_sec=0.05)
    worker = Worker(store, settings, client=AsyncMock())
    cycle_result = CycleResult(considered=2, signals=1, trades=0, exits=1)

    with patch("snipe_bot.worker.run_cycle", new=AsyncMock(return_value=cycle_result)) as mock_run:
        worker.start()
        assert worker.status == "running"
        assert store.status == "running"

        await asyncio.sleep(0.12)
        assert mock_run.call_count >= 1
        assert worker.last_cycle is not None
        assert worker.last_cycle["considered"] == 2
        assert worker.last_cycle["exits"] == 1
        assert "timings_ms" in worker.last_cycle
        assert "ts" in worker.last_cycle

        worker.pause()
        assert worker.status == "paused"
        assert store.status == "paused"

        calls_before = mock_run.call_count
        await asyncio.sleep(0.12)
        assert mock_run.call_count > calls_before

        await worker.stop()


@pytest.mark.asyncio
async def test_worker_resume_after_pause(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(poll_sec=0.05)
    worker = Worker(store, settings, client=AsyncMock())

    with patch("snipe_bot.worker.run_cycle", new=AsyncMock(return_value=CycleResult())):
        worker.start()
        await asyncio.sleep(0.06)
        worker.pause()
        assert worker.status == "paused"

        worker.start()
        assert worker.status == "running"
        assert store.status == "running"

        await worker.stop()
