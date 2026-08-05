from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from snipe_bot.store import PaperStore

logger = logging.getLogger(__name__)

try:
    import asyncpg
except ImportError:  # pragma: no cover - production dependency guard
    asyncpg = None  # type: ignore[assignment]


class StatePersistence:
    """Coalesced file/Postgres persistence outside the execution hot path."""

    def __init__(
        self,
        store: PaperStore,
        *,
        database_url: str = "",
        instance_id: str = "certainty-snipe-paper",
        flush_delay_ms: float = 25.0,
    ) -> None:
        self.store = store
        self.database_url = database_url.strip()
        self.instance_id = instance_id
        self.flush_delay = max(0.0, flush_delay_ms) / 1000.0
        self._event = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._connection: Any = None
        self._connected = False
        self._db_revision = -1
        self._last_file_flush_ms: float | None = None
        self._last_db_flush_ms: float | None = None
        self._last_error: str | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self.store.set_deferred_writes(True)
        self.store.set_change_callback(self._event.set)
        self._stop.clear()
        self._event.set()
        self._task = asyncio.create_task(self._run(), name="state-persistence")

    async def stop(self) -> None:
        self._stop.set()
        self._event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=8.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        self.store.set_change_callback(None)
        self.store.set_deferred_writes(False)
        if self.store.persistence_dirty:
            await asyncio.to_thread(self.store.flush)
        await self._close_database()

    async def _run(self) -> None:
        while True:
            await self._event.wait()
            self._event.clear()
            if self.flush_delay and not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.flush_delay)
                except asyncio.TimeoutError:
                    pass
                self._event.clear()
            await self._flush_once()
            if self._stop.is_set() and not self.store.persistence_dirty:
                return

    async def _flush_once(self) -> None:
        revision, serialized = self.store.persistence_snapshot()
        if revision > self.store.file_revision:
            started = time.perf_counter()
            try:
                await asyncio.to_thread(self.store.flush_serialized, revision, serialized)
                self._last_file_flush_ms = (time.perf_counter() - started) * 1000.0
            except Exception:
                self._last_error = "file_flush_failed"
                logger.exception("Background paper-state file flush failed")
                self._event.set()
                return
        if self.database_url and revision > self._db_revision:
            await self._flush_database(revision, serialized)

    async def _database(self) -> Any:
        if self._connection is not None and not self._connection.is_closed():
            return self._connection
        if asyncpg is None:
            raise RuntimeError("asyncpg_not_installed")
        self._connection = await asyncpg.connect(
            self.database_url,
            timeout=5.0,
            command_timeout=5.0,
        )
        await self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS snipe_bot_state (
                instance_id text PRIMARY KEY,
                revision bigint NOT NULL,
                payload jsonb NOT NULL,
                updated_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        self._connected = True
        return self._connection

    async def _flush_database(self, revision: int, serialized: str) -> None:
        started = time.perf_counter()
        try:
            connection = await self._database()
            await connection.execute(
                """
                INSERT INTO snipe_bot_state (instance_id, revision, payload, updated_at)
                VALUES ($1, $2, $3::jsonb, now())
                ON CONFLICT (instance_id) DO UPDATE SET
                    revision = EXCLUDED.revision,
                    payload = EXCLUDED.payload,
                    updated_at = now()
                """,
                self.instance_id,
                revision,
                serialized,
            )
            self._db_revision = revision
            self._last_db_flush_ms = (time.perf_counter() - started) * 1000.0
            self._last_error = None
        except Exception as exc:
            self._connected = False
            self._last_error = f"database_flush_failed:{type(exc).__name__}"
            logger.warning("Postgres state backup failed; local state remains durable: %s", type(exc).__name__)
            await self._close_database()

    async def _close_database(self) -> None:
        connection = self._connection
        self._connection = None
        self._connected = False
        if connection is not None and not connection.is_closed():
            try:
                await connection.close(timeout=2.0)
            except Exception:
                pass

    def health(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.database_url),
            "running": bool(self._task is not None and not self._task.done()),
            "database_connected": self._connected,
            "revision": self.store.revision,
            "file_revision": self.store.file_revision,
            "database_revision": self._db_revision,
            "dirty": self.store.persistence_dirty,
            "last_file_flush_ms": self._last_file_flush_ms,
            "last_database_flush_ms": self._last_db_flush_ms,
            "last_error": self._last_error,
        }
