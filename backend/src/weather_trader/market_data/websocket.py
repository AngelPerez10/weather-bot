from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .order_book import LocalOrderBook, OrderBookDesynchronizedError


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
    ) -> None:
        self._url = url
        self._reconnect_delay_seconds = reconnect_delay_seconds
        self._reconnect_delay_max_seconds = reconnect_delay_max_seconds
        self.books: dict[str, LocalOrderBook] = {}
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

    async def run(self, token_ids: list[str], stop: asyncio.Event) -> None:
        unique_ids = list(dict.fromkeys(token_ids))
        if not unique_ids:
            raise ValueError("At least one token ID is required")
        self.books = {token_id: LocalOrderBook(token_id) for token_id in unique_ids}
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
                    consecutive_failures = 0
                    self.connected = True
                    self.last_connected_at = datetime.now(UTC)
                    self.last_error = None
                    await socket.send(
                        json.dumps(
                            {
                                "assets_ids": unique_ids,
                                "type": "market",
                                "custom_feature_enabled": True,
                                "initial_dump": True,
                            }
                        )
                    )
                    heartbeat_task = asyncio.create_task(
                        self._heartbeat(socket, stop),
                        name="weather-clob-heartbeat",
                    )
                    async for raw_message in socket:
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
            except (
                ConnectionClosed,
                WebSocketException,
                OSError,
                OrderBookDesynchronizedError,
                TimeoutError,
            ) as exc:
                self.last_error = type(exc).__name__
                self.reconnect_count += 1
                consecutive_failures += 1
                self.invalidate()
                retry_delay = min(
                    self._reconnect_delay_seconds
                    * (2 ** min(consecutive_failures - 1, 4)),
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

    @staticmethod
    async def _heartbeat(socket: ClientConnection, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await socket.send("PING")
            try:
                await asyncio.wait_for(stop.wait(), timeout=10)
            except TimeoutError:
                pass

    def handle_message(self, raw_message: str | bytes) -> None:
        try:
            decoded: Any = json.loads(raw_message)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        messages = decoded if isinstance(decoded, list) else [decoded]
        changed_token_ids: set[str] = set()
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("event_type") == "book":
                token_id = str(message.get("asset_id", ""))
                if token_id in self.books:
                    self.books[token_id].apply(message)
                    changed_token_ids.add(token_id)
            elif message.get("event_type") == "price_change":
                token_ids = {
                    str(change.get("asset_id", ""))
                    for change in message.get("price_changes", [])
                }
                for token_id in token_ids:
                    if token_id in self.books:
                        try:
                            self.books[token_id].apply(message)
                        except OrderBookDesynchronizedError:
                            # Isolate one bad/out-of-order token instead of
                            # reconnecting and invalidating a whole 400-token
                            # shard. The runtime repairs it from the next REST
                            # snapshot while every other book remains live.
                            self.desync_count += 1
                        changed_token_ids.add(token_id)
            elif message.get("event_type") == "last_trade_price":
                trade = self._trade(message)
                if trade is not None and trade.token_id in self.books:
                    self._trades.append(trade)
                    self._trades = self._trades[-5000:]
                    changed_token_ids.add(trade.token_id)
        if changed_token_ids:
            self._updated_token_ids.update(changed_token_ids)
            self._update_version += 1
            self._update_event.set()

    def drain_trades(self) -> list[MarketTrade]:
        trades, self._trades = self._trades, []
        return trades

    def drain_updated_token_ids(self) -> set[str]:
        token_ids, self._updated_token_ids = self._updated_token_ids, set()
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
            timestamp = datetime.fromtimestamp(
                int(str(message["timestamp"])) / 1000, UTC
            )
            return MarketTrade(
                token_id=str(message["asset_id"]),
                price=Decimal(str(message["price"])),
                size=Decimal(str(message["size"])),
                side=str(message["side"]).upper(),
                traded_at=timestamp,
            )
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None

    def invalidate(self) -> None:
        for book in self.books.values():
            book.synchronized = False
