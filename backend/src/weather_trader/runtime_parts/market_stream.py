"""CLOB WebSocket subscriptions and hot-token selection."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from websockets.exceptions import ConnectionClosed, WebSocketException

from weather_trader.market_data import (
    LocalOrderBook,
    MarketWebSocketClient,
    OrderBookDesynchronizedError,
    merge_complementary_liquidity,
)
from weather_trader.paper import PaperCandidate
from weather_trader.runtime_parts.state import RuntimeState

logger = logging.getLogger("weather_trader.runtime")


class MarketStreamLayer(RuntimeState):
    """CLOB WebSocket subscriptions and hot-token selection."""

    def _outcome_pairs(self) -> dict[str, tuple[str, str]]:
        pairs: dict[str, tuple[str, str]] = {}
        for market in self._read_model.markets.values():
            no_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "no"),
                None,
            )
            yes_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "yes"),
                None,
            )
            if no_outcome is None or yes_outcome is None:
                continue
            pair = (no_outcome.token_id, yes_outcome.token_id)
            pairs[no_outcome.token_id] = pair
            pairs[yes_outcome.token_id] = pair
        return pairs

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
        books: dict[str, LocalOrderBook] = {}
        for token_id in relevant_token_ids:
            cached_book = self._book_cache.get(token_id)
            stream_book = stream.books.get(token_id)
            stream_is_current = bool(
                stream_book is not None
                and stream_book.synchronized
                and not (
                    cached_book is not None
                    and cached_book.received_at_ms is not None
                    and stream_book.received_at_ms is not None
                    and stream_book.received_at_ms < cached_book.received_at_ms
                )
            )
            if not stream_is_current:
                if cached_book is not None and cached_book.synchronized:
                    books[token_id] = cached_book.clone()
                continue
            assert stream_book is not None
            raw_book = stream_book.clone()
            if cached_book is not None:
                raw_book.tick_size = cached_book.tick_size
                raw_book.min_order_size = cached_book.min_order_size
            self._book_cache[token_id] = raw_book
            books[token_id] = raw_book.clone()
        for no_token_id, yes_token_id in pairs:
            no_book = books.get(no_token_id)
            yes_book = books.get(yes_token_id)
            if no_book is not None and yes_book is not None:
                merge_complementary_liquidity(no_book, yes_book)
        candidates = [
            replace(candidate, book=books[token_id])
            for token_id, candidate in self._paper_candidates.items()
            if token_id in books
        ]
        return candidates, books

    async def _ensure_market_stream(self, token_ids: list[str]) -> None:
        normalized = tuple(sorted(set(token_ids)))
        if not normalized:
            return
        shard_size = self._settings.paper_market_stream_max_tokens
        shards = tuple(
            normalized[index : index + shard_size]
            for index in range(0, len(normalized), shard_size)
        )
        if (
            shards == self._market_stream_token_shards
            and self._market_stream_tasks
            and all(not task.done() for task in self._market_stream_tasks)
        ):
            return
        for stop in self._market_stream_stops:
            stop.set()
        for task in self._market_stream_tasks:
            task.cancel()
        for task in self._market_stream_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except (
                ConnectionClosed,
                OrderBookDesynchronizedError,
                WebSocketException,
            ) as exc:
                logger.warning("Restarting failed market stream: %s", type(exc).__name__)
            except Exception as exc:
                # A completed stream task must never poison every future paper
                # cycle. Rebuild the shard and keep exits alive from REST.
                logger.exception(
                    "Replacing unexpectedly failed market stream: %s",
                    type(exc).__name__,
                )
        self._market_streams = [MarketWebSocketClient() for _ in shards]
        self._market_stream_stops = [asyncio.Event() for _ in shards]
        self._market_stream_tasks = [
            asyncio.create_task(
                stream.run(list(shard), stop),
                name=f"weather-clob-market-stream-{index}",
            )
            for index, (stream, shard, stop) in enumerate(
                zip(self._market_streams, shards, self._market_stream_stops),
                start=1,
            )
        ]
        self._market_stream = self._market_streams[0]
        self._market_stream_stop = self._market_stream_stops[0]
        self._market_stream_task = self._market_stream_tasks[0]
        self._market_stream_token_shards = shards
        self._market_stream_tokens = normalized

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
        for _, _, _, pair in sorted(
            ranked_markets.values(), key=lambda item: item[:3], reverse=True
        ):
            if len(selected | set(pair)) > maximum_tokens:
                continue
            selected.update(pair)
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
