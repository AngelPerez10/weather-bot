from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from time import perf_counter
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .order_book import LocalOrderBook, OrderBookDesynchronizedError
from .subscriptions import SubscriptionChanges


@dataclass(frozen=True)
class MarketTrade:
    token_id: str
    price: Decimal
    size: Decimal
    side: str
    traded_at: datetime


class MarketWebSocketClient:
    """Reconnectable public CLOB market channel; contains no user authentication."""

    def __init__(
        self,
        url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market",
        reconnect_delay_seconds: float = 2,
        reconnect_delay_max_seconds: float = 30,
        *,
        on_new_market: Callable[[str, str], None] | None = None,
        on_book_invalidated: Callable[[str], None] | None = None,
    ) -> None:
        self._on_new_market = on_new_market
        self._on_book_invalidated = on_book_invalidated
        self.first_pending_at: float | None = None
        self._url = url
        self._reconnect_delay_seconds = reconnect_delay_seconds
        self._reconnect_delay_max_seconds = reconnect_delay_max_seconds
        self.books: dict[str, LocalOrderBook] = {}
        self.subscriptions = SubscriptionChanges()
        self._trades: list[MarketTrade] = []
        self._update_event = asyncio.Event()
        self._update_version = 0
        self._updated_token_ids: set[str] = set()
        self.connected = False
        self.last_connected_at: datetime | None = None
        self.last_message_at: datetime | None = None
        self.reconnect_count = 0
        self.desync_count = 0
        self.last_error: str | None = None
        self.last_disconnect: str | None = None
        self.last_disconnect_at: datetime | None = None

    def follow(self, token_ids: tuple[str, ...]) -> None:
        """Keep healthy books and let the socket owner send only changed IDs."""
        self.subscriptions.change(token_ids)
        self.books = {
            token: self.books[token] if token in self.books else LocalOrderBook(token)
            for token in token_ids
        }
        self._updated_token_ids.intersection_update(self.books)
        if not self._updated_token_ids:
            self.first_pending_at = None
        self._trades = [trade for trade in self._trades if trade.token_id in self.books]

    async def run(self, token_ids: list[str], stop: asyncio.Event) -> None:
        if not token_ids:
            raise ValueError("At least one token ID is required")
        if not self.subscriptions.desired:
            self.follow(tuple(dict.fromkeys(token_ids)))
        consecutive_failures = 0
        while not stop.is_set():
            heartbeat_task: asyncio.Task[None] | None = None
            try:
                async with connect(
                    self._url,
                    ping_interval=None,
                    max_size=32 * 1024 * 1024,
                    open_timeout=10,
                    close_timeout=5,
                ) as socket:
                    self.connected = True
                    self.last_connected_at = datetime.now(UTC)
                    self.last_message_at = None
                    self.last_error = None
                    active = self.subscriptions.initial()
                    await socket.send(
                        json.dumps(
                            {
                                "assets_ids": sorted(active),
                                "type": "market",
                                "custom_feature_enabled": True,
                                "initial_dump": True,
                            }
                        )
                    )
                    heartbeat_task = asyncio.create_task(
                        self._send_controls(socket, stop, active),
                        name="weather-clob-subscriptions",
                    )
                    async for raw_message in socket:
                        consecutive_failures = 0
                        self.last_message_at = datetime.now(UTC)
                        control_message = (
                            raw_message.decode(errors="ignore")
                            if isinstance(raw_message, bytes)
                            else raw_message
                        ).strip()
                        if control_message == "PONG":
                            continue
                        if control_message == "PING":
                            await socket.send("PONG")
                            continue
                        self.handle_message(raw_message)
                        if stop.is_set():
                            break
                    if not stop.is_set():
                        # A clean server close also loses synchronization.
                        # Route it through the same bounded reconnect path.
                        raise ConnectionError("Market socket closed")
            except (
                ConnectionClosed,
                WebSocketException,
                OSError,
                OrderBookDesynchronizedError,
                TimeoutError,
            ) as exc:
                if not self.last_error or not isinstance(exc, ConnectionError):
                    self.last_error = type(exc).__name__
                self.last_disconnect = self.last_error
                if isinstance(exc, ConnectionClosed) and exc.rcvd is not None:
                    self.last_disconnect += f"({exc.rcvd.code})"
                self.last_disconnect_at = datetime.now(UTC)
                self.connected = False
                self.reconnect_count += 1
                consecutive_failures += 1
                self.invalidate()
                retry_delay = min(
                    self._reconnect_delay_seconds * (2 ** min(consecutive_failures - 1, 4)),
                    self._reconnect_delay_max_seconds,
                )
                try:
                    await asyncio.wait_for(stop.wait(), timeout=retry_delay)
                except TimeoutError:
                    pass
            finally:
                self.connected = False
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                self.invalidate()

    async def _send_controls(
        self, socket: ClientConnection, stop: asyncio.Event, active: set[str]
    ) -> None:
        loop = asyncio.get_running_loop()
        next_ping = loop.time()
        try:
            while not stop.is_set():
                async with asyncio.timeout(5):
                    if loop.time() >= next_ping:
                        latest = self.last_message_at or self.last_connected_at
                        if latest and (datetime.now(UTC) - latest).total_seconds() >= 25:
                            raise TimeoutError("Silent market channel")
                        await socket.send("PING")
                        self.subscriptions.check_missing()
                        next_ping = loop.time() + 10
                    if self.subscriptions.wakeup.is_set():
                        active = await self.subscriptions.reconcile(socket.send, active)
                try:
                    await asyncio.wait_for(
                        self.subscriptions.wakeup.wait(), max(0, next_ping - loop.time())
                    )
                except TimeoutError:
                    pass
        except (ConnectionClosed, WebSocketException, TimeoutError, OSError) as exc:
            # A partial subscribe cannot be retried on an unknown server state.
            # Reconnect this shard only, using its most recent desired set.
            self.last_error = type(exc).__name__
            self.connected = False
            self.invalidate()
            await socket.close()

    def handle_message(self, raw_message: str | bytes) -> None:
        received = perf_counter()
        try:
            decoded: Any = json.loads(raw_message)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        messages = decoded if isinstance(decoded, list) else [decoded]
        changed_token_ids: set[str] = set()
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("event_type") == "new_market":
                # Only a hint. Never subscribe, price or place orders from this payload.
                market_id, question = message.get("id"), message.get("question")
                if (
                    self._on_new_market is not None
                    and isinstance(market_id, str)
                    and 0 < len(market_id) <= 64
                    and isinstance(question, str)
                    and 0 < len(question) <= 1024
                ):
                    self._on_new_market(market_id, question)
            elif message.get("event_type") == "tick_size_change":
                # Wait for fresh lot metadata before quoting at a new tick.
                token_id = str(message.get("asset_id", ""))
                if token_id in self.books:
                    self._invalidate_token(token_id)
                    changed_token_ids.add(token_id)
            elif message.get("event_type") == "book":
                token_id = str(message.get("asset_id", ""))
                if token_id in self.books and self._apply_update(token_id, message):
                    changed_token_ids.add(token_id)
            elif message.get("event_type") == "price_change":
                changes = message.get("price_changes")
                if not isinstance(changes, list):
                    continue
                token_ids = {
                    str(change.get("asset_id", ""))
                    for change in changes
                    if isinstance(change, dict)
                }
                for token_id in token_ids:
                    if token_id in self.books and self._apply_update(token_id, message):
                        changed_token_ids.add(token_id)
            elif message.get("event_type") == "last_trade_price":
                trade = self._trade(message)
                if trade is not None and trade.token_id in self.books:
                    self._trades.append(trade)
                    self._trades = self._trades[-5000:]
                    changed_token_ids.add(trade.token_id)
        if changed_token_ids:
            if self.first_pending_at is None:
                self.first_pending_at = received
            self._updated_token_ids.update(changed_token_ids)
            self._update_version += 1
            self._update_event.set()

    def _invalidate_token(self, token_id: str) -> None:
        self.books[token_id].synchronized = False
        self.subscriptions.rebuild(token_id)
        if self._on_book_invalidated:
            self._on_book_invalidated(token_id)

    def _apply_update(self, token_id: str, message: dict[str, Any]) -> bool:
        # Never reconnect an entire shard for one malformed or late book.
        if token_id in self.subscriptions.waiting and message.get("event_type") != "book":
            return False
        was_valid = self.books[token_id].synchronized
        previous = self.books[token_id].revision
        try:
            self.books[token_id].apply(message)
            if self.books[token_id].synchronized:
                self.subscriptions.received(token_id)
            return previous is not self.books[token_id].revision
        except (KeyError, TypeError, ValueError, InvalidOperation, OrderBookDesynchronizedError):
            self.desync_count += 1
            # Malformed snapshots while already waiting must not trigger
            # an unbounded subscribe / malformed response loop.
            if was_valid or token_id not in self.subscriptions.waiting:
                self._invalidate_token(token_id)
            return True

    def drain_trades(self) -> list[MarketTrade]:
        trades, self._trades = self._trades, []
        return trades

    def drain_updated_token_ids(self) -> set[str]:
        token_ids, self._updated_token_ids = self._updated_token_ids, set()
        self.first_pending_at = None
        return token_ids

    @property
    def update_version(self) -> int:
        return self._update_version

    async def wait_for_update(self, after_version: int, timeout: float = 1.0) -> int:
        """Wait until market data advances, without losing a racing update."""

        if self._update_version != after_version:
            return self._update_version
        self._update_event.clear()
        if self._update_version != after_version:
            return self._update_version
        try:
            await asyncio.wait_for(self._update_event.wait(), timeout=timeout)
        except TimeoutError:
            pass
        return self._update_version

    @staticmethod
    def _trade(message: dict[str, Any]) -> MarketTrade | None:
        try:
            timestamp = datetime.fromtimestamp(int(str(message["timestamp"])) / 1000, UTC)
            price, size = Decimal(str(message["price"])), Decimal(str(message["size"]))
            side = str(message["side"]).upper()
            if (
                not price.is_finite()
                or not size.is_finite()
                or not 0 < price < 1
                or size <= 0
                or side not in {"BUY", "SELL"}
            ):
                return None
            return MarketTrade(str(message["asset_id"]), price, size, side, timestamp)
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError, OSError):
            return None

    def invalidate(self) -> None:
        self.subscriptions.waiting.update(self.subscriptions.desired)
        self._updated_token_ids.clear()
        self._trades.clear()
        self.first_pending_at = None
        for book in self.books.values():
            book.synchronized = False
