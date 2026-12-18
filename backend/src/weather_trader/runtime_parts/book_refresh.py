"""Reconcile REST snapshots off the decision path without replaying old books."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from time import perf_counter

from weather_trader.market_data import LocalOrderBook
from weather_trader.market_data.projections import current_snapshot
from weather_trader.runtime_parts.state import RuntimeState

logger = logging.getLogger("weather_trader.runtime")


class BookRefreshLayer(RuntimeState):
    def _stream_ready_for(self, token: str) -> bool:
        stream = self._stream_by_token.get(token)
        if stream is None:
            return True  # REST-only coverage outside the WebSocket budget.
        book = stream.books.get(token)
        return (
            stream.connected
            and book is not None
            and book.synchronized
            and token not in stream.subscriptions.waiting
        )

    def _usable_book(self, token: str) -> LocalOrderBook | None:
        if (
            token not in self._book_metadata
            or token in self._book_invalidations
            or not self._stream_ready_for(token)
        ):
            return None
        book = self._book_cache.get(token)
        return book if book is not None and book.synchronized else None

    def _execution_pair(
        self, no: str, yes: str, now_ms: int
    ) -> tuple[LocalOrderBook | None, LocalOrderBook | None]:
        max_age = min(
            self._settings.paper_entry_book_max_age_seconds,
            self._settings.paper_exit_book_max_age_seconds,
        )
        return self._projections.executable(
            self._usable_book(no), self._usable_book(yes), now_ms, max_age * 1000
        )

    def _request_books(self, wanted: set[str], now: datetime) -> None:
        if wanted != self._book_targets:
            self._book_targets = wanted
            self._book_metadata.intersection_update(wanted)
            for token in self._book_invalidations.keys() - wanted:
                del self._book_invalidations[token]
            self._projections.retain(wanted)
            for token in self._book_cache.keys() - wanted:
                del self._book_cache[token]
            self._book_missing_retry_at = None
            self._book_refresh_wakeup.set()
        if not wanted:
            return
        due = (
            self._book_reconciled_at is None
            or (now - self._book_reconciled_at).total_seconds()
            >= self._settings.paper_book_reconcile_seconds
        )
        if due or len(self._book_metadata) < len(wanted):
            self._book_refresh_wakeup.set()

    async def _run_book_refresh(self) -> None:
        while True:
            await self._book_refresh_wakeup.wait()
            self._book_refresh_wakeup.clear()
            try:
                await self._refresh_books(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - isolate REST outages from the book stream
                self._book_refresh_error = type(exc).__name__
                logger.warning("CLOB reconciliation unavailable: %s", self._book_refresh_error)
                await asyncio.sleep(5)

    async def _refresh_books(self, now: datetime) -> None:
        due = (
            self._book_reconciled_at is None
            or (now - self._book_reconciled_at).total_seconds()
            >= self._settings.paper_book_reconcile_seconds
        )
        if not due and self._book_missing_retry_at and now < self._book_missing_retry_at:
            return
        requested = self._book_targets if due else self._book_targets - self._book_metadata
        if not requested:
            return
        started = perf_counter()
        known = len(self._book_metadata)
        invalidations = self._book_invalidations.copy()
        fetched = await self._clob.books(sorted(requested))
        count = 0
        invalidated_during_request = False
        for token, book in fetched.items():
            if token not in requested or token not in self._book_targets:
                continue
            if invalidations.get(token) is not self._book_invalidations.get(token):
                # An out-of-order update or tick change invalidated this batch.
                invalidated_during_request = True
                continue
            if book.token_id != token or not book.synchronized:
                continue
            count += 1
            self._book_invalidations.pop(token, None)
            self._book_metadata.add(token)
            cached = self._book_cache.get(token)
            if (
                cached is not None
                and cached.synchronized
                and (
                    (cached.received_at_ms or 0) > (book.received_at_ms or 0)
                    or (cached.timestamp_ms or 0) > (book.timestamp_ms or 0)
                )
            ):
                # A newer WebSocket update arrived while another REST batch
                # was in flight. Retain its prices and the exchange lot rules.
                cached.tick_size = book.tick_size
                cached.min_order_size = book.min_order_size
            else:
                self._book_cache[token] = book
            for stream in self._market_streams:
                current = stream.books.get(token)
                if (
                    current is not None
                    and not current.synchronized
                    and token not in stream.subscriptions.waiting
                ):
                    stream.books[token] = book.clone()
        finished = datetime.now(UTC)
        if due:
            self._book_reconciled_at = finished
        self._book_missing_retry_at = (
            None if invalidated_during_request else finished + timedelta(seconds=5)
        )
        self._book_refresh_error = None if count == len(requested) else "partial_book_refresh"
        self._book_refresh_ms = (perf_counter() - started) * 1000
        self._book_universe_dirty = True
        if len(self._book_metadata) > known:
            self._paper_force_full_entry_sweep = True
            self._paper_entry_inputs_revision += 1
        self._paper_cycle_wakeup.set()

    def _refresh_stream_snapshots(self, wanted: set[str], now: datetime) -> None:
        for stream in self._market_streams:
            if not stream.connected:
                continue
            # A periodic timer is never evidence of a current price. Anchor
            # validation to the last actual message on this connection.
            last = stream.last_message_at
            validated = int(last.timestamp() * 1000) if last and last <= now else None
            for token, book in stream.books.items():
                if (
                    token in wanted
                    and book.synchronized
                    and token not in self._book_invalidations
                    and token not in stream.subscriptions.waiting
                ):
                    self._book_cache[token] = current_snapshot(
                        book, self._book_cache.get(token), validated
                    )

    def _raw_book(self, token: str) -> LocalOrderBook | None:
        """Latest direct ask, including a stream update not drained by the reactor yet."""
        if token in self._book_invalidations:
            return None
        cached = self._book_cache.get(token)
        for stream in self._market_streams:
            book = stream.books.get(token)
            if book is not None:
                if not stream.connected or not book.synchronized:
                    return None
                # A heartbeat can confirm an unchanged book, but must never
                # masquerade as an earlier price mutation or a future proof.
                snapshot = current_snapshot(book, cached).clone()
                if stream.last_message_at is not None:
                    snapshot.validated_at_ms = max(
                        int(stream.last_message_at.timestamp() * 1000),
                        snapshot.validated_at_ms or 0,
                    )
                return snapshot
        return cached
