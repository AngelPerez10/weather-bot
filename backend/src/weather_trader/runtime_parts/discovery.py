"""Market discovery, bounded incremental scans and source verification."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from weather_trader.discovery.service import MarketRow, temperature_events
from weather_trader.domain.models import ResolutionSpec
from weather_trader.runtime_parts.state import RuntimeState
from weather_trader.weather.validation import SourceHealth

logger = logging.getLogger("weather_trader.runtime")


class DiscoveryLayer(RuntimeState):
    """Serialize writers, and publish each view atomically to the paper loop."""

    def _verified_source_set(self, now: datetime) -> frozenset[str]:
        ttl = timedelta(seconds=self._settings.resolution_source_verify_ttl_seconds)
        return frozenset(
            url
            for url, (accessible, checked_at) in self._verified_sources.items()
            if accessible and now - checked_at < ttl
        )

    async def _verify_resolution_sources(self, sources: set[str], now: datetime) -> None:
        pending = [
            url for url in sorted(sources) if url and self._source_retry_at.get(url, now) <= now
        ]
        if not pending:
            return
        semaphore = asyncio.Semaphore(self._settings.resolution_source_verify_concurrency)

        async def check(url: str) -> tuple[str, SourceHealth]:
            async with semaphore:
                try:
                    return url, await self._source_verifier.verify(url)
                except Exception:  # noqa: BLE001 - unproven URL must leave its markets blocked
                    return url, SourceHealth(False, now, "resolution_source_unreachable")

        for url, health in await asyncio.gather(*(check(url) for url in pending)):
            if health.reason == "verification_deferred":
                # A quota reservation is not a failed URL. An existing proof
                # still expires on its original deadline, without extension.
                self._source_retry_at[url] = now + timedelta(
                    seconds=health.retry_after_seconds or 5
                )
                continue
            self._sources_waiting_for_date.discard(url)
            if health.accessible:
                if url in self._source_failures:
                    self._discovery_recovered_count += 1
                    del self._source_failures[url]
                # Revalidate shortly before expiry. No extension on timeout.
                ttl = self._settings.resolution_source_verify_ttl_seconds
                delay = ttl - min(30, ttl // 10)
            elif health.reason == "source_date_unavailable":
                self._sources_waiting_for_date.add(url)
                self._source_failures.pop(url, None)
                delay = health.retry_after_seconds or 60
            else:
                failures = self._source_failures.get(url, 0) + 1
                self._source_failures[url] = failures
                base = self._settings.resolution_source_retry_seconds
                delay = max(
                    min(base * 2 ** min(failures - 1, 5), 1800), health.retry_after_seconds or 0
                )
            self._verified_sources[url] = (health.accessible, now)
            self._source_retry_at[url] = now + timedelta(seconds=delay)
        self._count_sources(now)

    def _count_sources(self, now: datetime) -> None:
        self._paper_verified_source_count = len(self._verified_source_set(now))
        self._paper_unverified_source_count = (
            len(self._verified_sources) - self._paper_verified_source_count
        )

    def _due_batch(self, specs: Iterable[ResolutionSpec], now: datetime) -> set[str]:
        # The same station has different contractual URLs on different days.
        # Verify current-day contracts first without treating one URL as proof
        # for any other day, even at a station we already know.
        priorities: dict[str, tuple[int, datetime, datetime]] = {}
        for spec in specs:
            url = spec.resolution_source
            if not url:
                continue
            if url not in self._verified_sources:
                self._verified_sources[url] = (False, now)
                self._source_retry_at[url] = now
            due = self._source_retry_at.get(url, now)
            if due > now:
                continue
            start, end = spec.observation_window_start, spec.observation_window_end
            active = start is not None and end is not None and start <= now < end
            priority = (0 if active else 1, due, start or now)
            if url not in priorities or priority < priorities[url]:
                priorities[url] = priority
        limit = self._settings.resolution_source_verify_concurrency
        return set(sorted(priorities, key=priorities.__getitem__)[:limit])

    def _recheck_rows(self, rows: Iterable[MarketRow], verified: frozenset[str]) -> list[MarketRow]:
        updates = []
        for market, spec in rows:
            url = spec.resolution_source
            if not url or "resolution_source_host_not_allowed" in spec.ambiguities:
                continue
            accessible = url in verified
            unproven = "primary_source_unverified" in spec.ambiguities
            if accessible == unproven:
                updates.append(self._service.recheck_source(market, spec, accessible))
        return updates

    async def _parse_markets(self, events: list[dict[str, Any]]) -> list[MarketRow]:
        before = self._verified_source_set(datetime.now(UTC))
        rows = await asyncio.to_thread(self._service.parse_events, events, before)
        now = datetime.now(UTC)
        batch = self._due_batch((spec for _, spec in rows), now)
        if batch:
            await self._verify_resolution_sources(batch, now)
        after = self._verified_source_set(datetime.now(UTC))
        if before == after:
            return rows
        changes = await asyncio.to_thread(self._recheck_rows, rows, after)
        by_id = {market.market_id: (market, spec) for market, spec in changes}
        return [by_id.get(row[0].market_id, row) for row in rows]

    async def _publish(self, updates: list[MarketRow], *, full: bool = False) -> None:
        model = self._read_model
        if full:
            rows = updates
        else:
            by_id = {market.market_id: (market, spec) for market, spec in updates}
            for key in by_id.keys() & model.markets.keys():
                for outcome in model.markets[key].outcomes:
                    self._paper_candidates.pop(outcome.token_id, None)
            rows = [
                by_id.pop(key) if key in by_id else (market, model.specs[key])
                for key, market in model.markets.items()
            ]
            rows.extend(by_id.values())
        model.replace(rows)
        if full and self._race_log is not None:
            self._race_log.retain_markets(set(model.markets))
        # Do not let the reactor reuse a candidate with a superseded contract.
        if full:
            self._paper_candidates = {
                token: candidate
                for token, candidate in self._paper_candidates.items()
                if candidate.spec == model.specs.get(candidate.market.market_id)
                and candidate.market == model.markets.get(candidate.market.market_id)
            }
            self._paper_force_full_entry_sweep = True
        else:
            for market, spec in updates:
                for outcome in market.outcomes:
                    self._paper_candidates.pop(outcome.token_id, None)
                if spec.station_id:
                    self._paper_pending_entry_station_ids.add(spec.station_id.upper())
        self._paper_entry_inputs_revision += 1
        self._paper_cycle_wakeup.set()
        if full:
            self.last_success_at = datetime.now(UTC)
        try:
            await self._repository.upsert(updates)
        except Exception as exc:  # noqa: BLE001 - the optional audit mirror can fail independently
            self.last_error = type(exc).__name__
            logger.warning("Discovery audit unavailable: %s", self.last_error)
        else:
            if full:
                self.last_error = None

    async def refresh(self) -> int:
        """Only a complete, successful Gamma traversal may remove markets."""
        async with self._refresh_lock:
            events = [event async for event in self._client.iter_active_events()]
            rows = await self._parse_markets(events)
            active = {spec.resolution_source for _, spec in rows}
            for url in self._verified_sources.keys() - active:
                self._verified_sources.pop(url)
                self._source_failures.pop(url, None)
                self._sources_waiting_for_date.discard(url)
                self._source_retry_at.pop(url, None)
            self._count_sources(datetime.now(UTC))
            await self._publish(rows, full=True)
            return len(rows)

    async def _refresh_recent(self) -> int:
        async with self._refresh_lock:
            events = await self._client.recent_events(self._settings.discovery_recent_limit)
            known = self._read_model.markets
            changed = []
            for event in temperature_events(events):
                listings = [
                    raw
                    for raw in event.get("markets") or ()
                    if raw.get("id")
                    and (
                        (previous := known.get(str(raw["id"]))) is None
                        or self._service.contract_changed(event, raw, previous)
                    )
                ]
                if listings:
                    changed.append({**event, "markets": listings})
            before = self._verified_source_set(datetime.now(UTC))
            rows = await self._parse_markets(changed) if changed else []
            added = sum(market.market_id not in known for market, _ in rows)
            if rows:
                after = self._verified_source_set(datetime.now(UTC))
                if after != before:
                    updates = await asyncio.to_thread(self._changed_sources, after)
                    seen = {market.market_id for market, _ in rows}
                    rows.extend(row for row in updates if row[0].market_id not in seen)
                await self._publish(rows)
                self._discovery_added_count += added
            self._discovery_recent_at = datetime.now(UTC)
            self._discovery_recent_count += 1
            return added

    def _changed_sources(self, verified: frozenset[str]) -> list[MarketRow]:
        model = self._read_model
        return self._recheck_rows(
            ((model.markets[key], spec) for key, spec in model.specs.items()), verified
        )

    async def _recheck_due_sources(self) -> int:
        async with self._refresh_lock:
            now = datetime.now(UTC)
            if not any(at <= now for at in self._source_retry_at.values()):
                return 0
            due = self._due_batch(self._read_model.specs.values(), now)
            if not due:
                return 0
            await self._verify_resolution_sources(due, now)
            updates = await asyncio.to_thread(
                self._changed_sources, self._verified_source_set(datetime.now(UTC))
            )
            if updates:
                await self._publish(updates)
            return len(updates)

    async def _run_source_retries(self) -> None:
        while True:
            await asyncio.sleep(2)
            if self._refresh_lock.locked():
                continue
            try:
                await asyncio.wait_for(
                    self._recheck_due_sources(), self._settings.discovery_refresh_timeout_seconds
                )
                self._discovery_retry_error = None
            except Exception as exc:  # noqa: BLE001 - independent source worker must retry
                self._discovery_retry_error = type(exc).__name__
                logger.warning("Resolution source retry failed: %s", self._discovery_retry_error)

    async def _run_fast_discovery(self) -> None:
        interval = self._settings.discovery_recent_interval_seconds
        loop = asyncio.get_running_loop()
        earliest = 0.0
        while True:
            try:
                await asyncio.wait_for(self._discovery_wakeup.wait(), timeout=interval)
            except TimeoutError:
                pass
            # Multiple shards can report the same listing. Coalesce bursts.
            await asyncio.sleep(max(0.0, earliest - loop.time()))
            self._discovery_wakeup.clear()
            if self.last_success_at is None:
                continue
            earliest = loop.time() + 5
            try:
                await asyncio.wait_for(
                    self._refresh_recent(), self._settings.discovery_refresh_timeout_seconds
                )
                self._discovery_recent_error = None
            except Exception as exc:  # noqa: BLE001 - retain the last successful snapshot
                self._discovery_recent_error = type(exc).__name__
                logger.warning("Recent discovery unavailable: %s", self._discovery_recent_error)
