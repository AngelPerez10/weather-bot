"""CLOB WebSocket subscriptions and hot-token selection."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from weather_trader.market_data import LocalOrderBook, MarketWebSocketClient
from weather_trader.market_data.projections import current_snapshot
from weather_trader.market_data.subscriptions import plan_shards
from weather_trader.paper import PaperCandidate
from weather_trader.runtime_parts.book_refresh import BookRefreshLayer

logger = logging.getLogger("weather_trader.runtime")


class MarketStreamLayer(BookRefreshLayer):
    """CLOB WebSocket subscriptions and hot-token selection."""

    def _outcome_pairs(self) -> dict[str, tuple[str, str]]:
        return self._contracts().pairs

    def _stream_update_candidates(
        self,
        stream: MarketWebSocketClient,
        updated_token_ids: set[str],
    ) -> tuple[list[PaperCandidate], dict[str, LocalOrderBook]]:
        relevant_token_ids: set[str] = set()
        pairs: set[tuple[str, str]] = set()
        for token_id in updated_token_ids:
            pair = self._paper_outcome_pairs.get(token_id)
            if pair is None:
                relevant_token_ids.add(token_id)
                continue
            pairs.add(pair)
            relevant_token_ids.update(pair)
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        books: dict[str, LocalOrderBook] = {}
        for token_id in relevant_token_ids:
            if token_id in self._book_invalidations or not self._stream_ready_for(token_id):
                continue
            cached_book = self._book_cache.get(token_id)
            owner = self._stream_by_token.get(token_id, stream)
            stream_book = owner.books.get(token_id)
            if stream_book is not None:
                if not stream_book.synchronized:
                    continue
                last = owner.last_message_at
                validated = int(last.timestamp() * 1000) if last else None
                self._book_cache[token_id] = current_snapshot(stream_book, cached_book, validated)
            if (
                token_id not in self._paper_outcome_pairs
                and (book := self._usable_book(token_id)) is not None
            ):
                books[token_id] = book.clone()
        for no_token_id, yes_token_id in pairs:
            no, yes = self._execution_pair(no_token_id, yes_token_id, now_ms)
            if no is not None:
                books[no_token_id] = no
            if yes is not None:
                books[yes_token_id] = yes
        candidates = [
            replace(
                candidate, book=book, tick_size=book.tick_size, min_order_size=book.min_order_size
            )
            for token_id in sorted(
                books, key=lambda token: self._contracts().token_order.get(token, -1)
            )
            if (candidate := self._paper_candidates.get(token_id)) is not None
            and token_id in self._book_metadata
            and (book := books[token_id]).synchronized
        ]
        return candidates, books

    async def _ensure_market_stream(self, token_ids: list[str]) -> None:
        normalized = tuple(sorted(set(token_ids)))
        if (
            normalized == self._market_stream_tokens
            and len(self._market_stream_tasks) == len(self._market_stream_token_shards)
            and all(not task.done() for task in self._market_stream_tasks)
        ):
            return
        previous = self._market_stream_token_shards
        # Group new outcomes by local midnight, then keep their membership
        # stable. One city's day change needn't touch every connection.
        index_by_token = self._contracts()
        ordered = tuple(sorted(normalized, key=index_by_token.subscription_order))
        plan = plan_shards(ordered, previous, self._settings.paper_market_stream_max_tokens)
        streams: list[MarketWebSocketClient] = []
        stops: list[asyncio.Event] = []
        tasks: list[asyncio.Task[None]] = []
        retired: list[asyncio.Task[None]] = []
        for index, shard in enumerate(plan):
            if index < len(self._market_stream_tasks):
                stream = self._market_streams[index]
                stop = self._market_stream_stops[index]
                task = self._market_stream_tasks[index]
                if not shard or task.done():
                    stop.set()
                    task.cancel()
                    retired.append(task)
                else:
                    if previous[index] != shard:
                        stream.follow(shard)
                    streams.append(stream)
                    stops.append(stop)
                    tasks.append(task)
                    continue
            if not shard:
                continue
            stream = MarketWebSocketClient(
                on_new_market=self._on_new_market,
                on_book_invalidated=self._invalidate_book,
            )
            stream.follow(shard)
            stop = asyncio.Event()
            task = asyncio.create_task(
                stream.run(list(shard), stop),
                name=f"weather-clob-market-stream-{index + 1}",
            )
            streams.append(stream)
            stops.append(stop)
            tasks.append(task)

        # Publish the whole routing table before yielding to the reactor.
        self._market_streams = streams
        self._stream_by_token = {token: owner for owner in streams for token in owner.books}
        self._market_stream_stops = stops
        self._market_stream_tasks = tasks
        if streams:
            self._market_stream = streams[0]
        self._market_stream_stop = stops[0] if stops else None
        self._market_stream_task = tasks[0] if tasks else None
        self._market_stream_token_shards = tuple(shard for shard in plan if shard)
        self._market_stream_tokens = normalized
        if retired:
            for error in await asyncio.gather(*retired, return_exceptions=True):
                if isinstance(error, Exception):
                    logger.warning("Replaced failed market stream: %s", type(error).__name__)

    def _select_hot_stream_tokens(
        self,
        candidates: Sequence[PaperCandidate],
        outcome_pairs: dict[str, tuple[str, str]],
        retained_token_ids: Sequence[str],
    ) -> tuple[str, ...]:
        """Cover the full universe, ranking only if the shard budget is exceeded."""

        maximum_tokens = (
            self._settings.paper_market_stream_max_tokens
            * self._settings.paper_market_stream_max_connections
        )
        complete_universe = set(retained_token_ids) | {
            candidate.token_id for candidate in candidates
        }
        if len(complete_universe) <= maximum_tokens:
            return tuple(sorted(complete_universe))

        ranked_markets: dict[str, tuple[Decimal, Decimal, Decimal, tuple[str, ...]]] = {}
        for candidate in candidates:
            ask = candidate.book.best_ask
            if ask is None:
                continue
            forecast_yes = self._paper._forecast_probability_yes(candidate)
            if forecast_yes is None:
                confidence = Decimal(0)
            elif candidate.outcome == "Yes":
                confidence = forecast_yes
            else:
                confidence = Decimal(1) - forecast_yes
            if self._settings.paper_reference_entry_floor <= ask <= Decimal("0.98"):
                price_tier = Decimal(3)
            elif ask == Decimal("0.99"):
                price_tier = Decimal(2)
            elif Decimal("0.60") <= ask < Decimal(1):
                price_tier = Decimal(1)
            else:
                price_tier = Decimal(0)
            pair = outcome_pairs.get(candidate.token_id) or (candidate.token_id,)
            # Actionable books keep both outcomes for synthetic liquidity. For
            # pre-entry 1.00 books, watch the high-confidence token itself so a
            # sudden 0.97 ask can be detected without spending two stream slots.
            watch_tokens = pair if price_tier > 0 else (candidate.token_id,)
            score = (
                price_tier,
                confidence,
                -abs(ask - self._settings.paper_reference_target_entry),
                watch_tokens,
            )
            previous = ranked_markets.get(candidate.market.market_id)
            if previous is None or score[:3] > previous[:3]:
                ranked_markets[candidate.market.market_id] = score

        selected = set(retained_token_ids)
        for _, _, _, tokens in sorted(
            ranked_markets.values(), key=lambda item: item[:3], reverse=True
        ):
            if len(selected | set(tokens)) > maximum_tokens:
                continue
            selected.update(tokens)
        return tuple(sorted(selected))

    @staticmethod
    def _book_received_at(book: LocalOrderBook | None) -> datetime | None:
        if book is None:
            return None
        timestamp_ms = book.validated_at_ms or book.received_at_ms or book.timestamp_ms
        if timestamp_ms is None:
            return None
        return datetime.fromtimestamp(timestamp_ms / 1000, UTC)

    def _market_stream_connected(self) -> bool:
        return bool(self._market_streams) and all(
            stream.connected for stream in self._market_streams
        )
