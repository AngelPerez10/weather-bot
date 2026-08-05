from __future__ import annotations

import asyncio
import json

import pytest

from snipe_bot.persistence import StatePersistence
from snipe_bot.store import PaperStore


@pytest.mark.asyncio
async def test_deferred_persistence_flushes_without_blocking_store_save(tmp_path):
    path = tmp_path / "paper.json"
    store = PaperStore(path, bank_usd=1000.0)
    persistence = StatePersistence(store, flush_delay_ms=1.0)
    persistence.start()

    store.status = "running"
    store.save()
    revision = store.revision
    assert store.file_revision < revision

    await asyncio.sleep(0.03)

    assert store.file_revision == revision
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "running"
    await persistence.stop()


@pytest.mark.asyncio
async def test_persistence_stop_flushes_latest_revision(tmp_path):
    path = tmp_path / "paper.json"
    store = PaperStore(path, bank_usd=1000.0)
    persistence = StatePersistence(store, flush_delay_ms=1000.0)
    persistence.start()
    store.status = "paused"
    store.save()

    await persistence.stop()

    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "paused"
    assert store.persistence_dirty is False
