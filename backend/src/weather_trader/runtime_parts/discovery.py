"""Market discovery refresh and resolution-source verification."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from weather_trader.runtime_parts.state import RuntimeState

logger = logging.getLogger("weather_trader.runtime")


class DiscoveryLayer(RuntimeState):
    """Market discovery refresh and resolution-source verification."""

    def _verified_source_set(self, now: datetime) -> frozenset[str]:
        ttl = timedelta(seconds=self._settings.resolution_source_verify_ttl_seconds)
        return frozenset(
            url
            for url, (accessible, checked_at) in self._verified_sources.items()
            if accessible and now - checked_at <= ttl
        )

    async def _verify_resolution_sources(
        self, sources: set[str], now: datetime
    ) -> None:
        """Health-check the resolution URLs whose verdict is missing or stale.

        Distinct URLs are far fewer than markets -- one per station -- so this
        stays cheap even though every market carries one.
        """

        ttl = timedelta(seconds=self._settings.resolution_source_verify_ttl_seconds)
        pending = [
            url
            for url in sources
            if url
            and (
                url not in self._verified_sources
                or now - self._verified_sources[url][1] > ttl
            )
        ]
        if not pending:
            return
        semaphore = asyncio.Semaphore(
            self._settings.resolution_source_verify_concurrency
        )

        async def check(url: str) -> tuple[str, bool]:
            async with semaphore:
                try:
                    health = await self._source_verifier.verify(url)
                except Exception:  # noqa: BLE001 - an error is simply "unproven"
                    return url, False
                return url, health.accessible

        for url, accessible in await asyncio.gather(
            *(check(url) for url in pending)
        ):
            self._verified_sources[url] = (accessible, now)
        # Only keep verdicts for URLs still present in the live universe.
        self._verified_sources = {
            url: value
            for url, value in self._verified_sources.items()
            if url in sources
        }
        self._paper_verified_source_count = sum(
            1 for accessible, _ in self._verified_sources.values() if accessible
        )
        self._paper_unverified_source_count = (
            len(self._verified_sources) - self._paper_verified_source_count
        )

    async def refresh(self) -> int:
        async with self._refresh_lock:
            events = [event async for event in self._client.iter_active_events()]
            now = datetime.now(UTC)
            rows = self._service.parse_events(events, self._verified_source_set(now))
            # Parsing is offline, so the first pass reveals which URLs exist.
            # Health-check them, and reparse when that changes any verdict so a
            # newly proven source takes effect in this cycle rather than the next.
            before = self._verified_source_set(now)
            await self._verify_resolution_sources(
                {
                    spec.resolution_source
                    for _, spec in rows
                    if spec.resolution_source
                },
                now,
            )
            after = self._verified_source_set(now)
            if after != before:
                rows = self._service.parse_events(events, after)
            # Discovery must keep trading from the fresh Gamma snapshot even
            # when the audit database is unavailable.
            self._read_model.replace(rows)
            self._paper_entry_inputs_revision += 1
            self._paper_force_full_entry_sweep = True
            self.last_success_at = datetime.now(UTC)
            try:
                await self._repository.upsert(rows)
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.warning(
                    "Discovery refreshed %d markets in memory; database unavailable: %s",
                    len(rows),
                    type(exc).__name__,
                )
            else:
                self.last_error = None
                logger.info("Discovery refresh persisted %d temperature markets", len(rows))
            return len(rows)
