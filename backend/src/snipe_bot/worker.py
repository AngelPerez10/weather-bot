from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

import httpx

from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.strategy import CycleResult, run_cycle


class Worker:
    def __init__(
        self,
        store: PaperStore,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self._client = client
        self._owns_client = client is None
        self._task: asyncio.Task[None] | None = None
        self._last_cycle: dict[str, Any] | None = None

    @property
    def status(self) -> str:
        return self.store.status

    @property
    def last_cycle(self) -> dict[str, Any] | None:
        return self._last_cycle

    def start(self) -> None:
        self.store.status = "running"
        self.store.save()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def pause(self) -> None:
        self.store.status = "paused"
        self.store.save()

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.store.status = "stopped"
        self.store.save()

    async def _loop(self) -> None:
        client = self._client
        if client is None:
            client = httpx.AsyncClient()
            self._client = client

        try:
            while True:
                t0 = time.perf_counter()
                try:
                    result = await run_cycle(self.store, self.settings, client)
                except Exception:
                    logger.exception("Worker cycle failed")
                    result = CycleResult()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self._last_cycle = _cycle_payload(result, elapsed_ms)
                await asyncio.sleep(self.settings.poll_sec)
        except asyncio.CancelledError:
            if self._owns_client and self._client is not None:
                await self._client.aclose()
            raise


def _cycle_payload(result: CycleResult, elapsed_ms: float) -> dict[str, Any]:
    return {
        "considered": result.considered,
        "signals": result.signals,
        "trades": result.trades,
        "exits": result.exits,
        "skipped_reasons": dict(result.skipped_reasons),
        "timings_ms": {"cycle": round(elapsed_ms, 2)},
        "ts": int(time.time()),
    }
