from __future__ import annotations

"""Low-latency public Polymarket CLOB market-channel client.

The feed keeps the top ask and its available size in memory.  Strategy cycles
read that cache without a network round trip and fall back to REST whenever a
new token has not received its initial book snapshot or the socket is down.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import websockets

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BestAsk:
    price: float | None
    size: float
    updated_at: float


class ClobBookFeed:
    def __init__(self, url: str) -> None:
        self.url = url
        self._desired_tokens: set[str] = set()
        self._asks: dict[str, dict[float, float]] = {}
        self._best: dict[str, BestAsk] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._subscriptions_changed = asyncio.Event()
        self._book_changed = asyncio.Event()
        self._connected = False
        self._reconnects = 0
        self._last_message_at = 0.0

    @property
    def connected(self) -> bool:
        return self._connected

    def health(self) -> dict[str, int | bool | float | None]:
        """Small operational snapshot used to verify book prewarming."""

        return {
            "connected": self._connected,
            "subscribed_tokens": len(self._desired_tokens),
            "cached_tokens": len(self._best),
            "reconnects": self._reconnects,
            "last_message_age_ms": (
                round((time.monotonic() - self._last_message_at) * 1000.0, 2)
                if self._last_message_at > 0
                else None
            ),
        }

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="clob-book-feed")

    async def stop(self) -> None:
        self._stop.set()
        self._subscriptions_changed.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._connected = False

    def set_tokens(self, token_ids: list[str]) -> None:
        desired = {str(token_id) for token_id in token_ids if token_id}
        if desired != self._desired_tokens:
            self._desired_tokens = desired
            self._subscriptions_changed.set()

    def add_tokens(self, token_ids: list[str]) -> None:
        """Warm urgent tokens without dropping the normal subscription set."""
        added = {str(token_id) for token_id in token_ids if token_id}
        desired = self._desired_tokens | added
        if desired != self._desired_tokens:
            self._desired_tokens = desired
            self._subscriptions_changed.set()

    async def wait_for_update(self, timeout: float) -> bool:
        """Wake the strategy as soon as a subscribed sell book changes."""

        if timeout <= 0:
            return self._book_changed.is_set()
        try:
            await asyncio.wait_for(self._book_changed.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False
        finally:
            self._book_changed.clear()

    def get_many(
        self,
        token_ids: list[str],
        *,
        max_age_seconds: float = 0.0,
    ) -> dict[str, tuple[float | None, float]]:
        if not self._connected:
            return {}
        now = time.monotonic()
        result: dict[str, tuple[float | None, float]] = {}
        for raw_token_id in token_ids:
            token_id = str(raw_token_id)
            best = self._best.get(token_id)
            # A quiet book is not stale: while the socket is connected the
            # server sends every level change. A positive TTL remains
            # available for operators who explicitly prefer periodic REST
            # validation.
            if best is None or (max_age_seconds > 0 and now - best.updated_at > max_age_seconds):
                continue
            result[token_id] = (best.price, best.size)
        return result

    def _replace_book(self, asset_id: str, asks: Any) -> None:
        levels: dict[float, float] = {}
        if isinstance(asks, list):
            for level in asks:
                if not isinstance(level, dict):
                    continue
                try:
                    price = float(level["price"])
                    size = float(level["size"])
                except (KeyError, TypeError, ValueError):
                    continue
                if size > 0:
                    levels[price] = size
        self._asks[asset_id] = levels
        self._update_best(asset_id)

    def _change_level(self, asset_id: str, price: Any, size: Any) -> None:
        try:
            parsed_price = float(price)
            parsed_size = float(size)
        except (TypeError, ValueError):
            return
        levels = self._asks.setdefault(asset_id, {})
        current = self._best.get(asset_id)
        now = time.monotonic()
        if parsed_size <= 0:
            levels.pop(parsed_price, None)
            # Removing a non-best level cannot change the executable ask.
            # Re-scan the book only when the current best disappeared.
            if current is None or current.price == parsed_price:
                self._update_best(asset_id)
            return

        levels[parsed_price] = parsed_size
        # Price-change traffic is much hotter than full book snapshots.  The
        # previous implementation called min(levels) after every update,
        # including deep levels that cannot affect the top of book.  Updating
        # the cached best incrementally keeps the websocket consumer ahead of
        # bursts immediately after a goal.
        if current is None or current.price is None or parsed_price <= current.price:
            self._best[asset_id] = BestAsk(price=parsed_price, size=parsed_size, updated_at=now)

    def _update_best(self, asset_id: str) -> None:
        levels = self._asks.get(asset_id, {})
        if not levels:
            # Cache the empty snapshot as well. Otherwise an illiquid token
            # triggers a REST fallback ten times per second forever.
            self._best[asset_id] = BestAsk(price=None, size=0.0, updated_at=time.monotonic())
            return
        price = min(levels)
        self._best[asset_id] = BestAsk(price=price, size=levels[price], updated_at=time.monotonic())

    def handle_message(self, payload: Any) -> None:
        messages = payload if isinstance(payload, list) else [payload]
        for message in messages:
            if not isinstance(message, dict):
                continue
            event_type = str(message.get("event_type") or message.get("type") or "").casefold()
            if event_type == "book":
                asset_id = str(message.get("asset_id") or "")
                if asset_id:
                    self._replace_book(asset_id, message.get("asks"))
                    self._book_changed.set()
                continue
            if event_type != "price_change":
                continue
            changes = message.get("price_changes")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict) or str(change.get("side") or "").upper() != "SELL":
                    continue
                asset_id = str(change.get("asset_id") or "")
                if asset_id:
                    self._change_level(asset_id, change.get("price"), change.get("size"))
                    self._book_changed.set()

    async def _subscription_loop(self, socket: Any, subscribed: set[str]) -> None:
        while not self._stop.is_set():
            await self._subscriptions_changed.wait()
            self._subscriptions_changed.clear()
            desired = set(self._desired_tokens)
            added = desired - subscribed
            removed = subscribed - desired
            if added:
                await socket.send(
                    json.dumps(
                        {
                            "operation": "subscribe",
                            "assets_ids": sorted(added),
                            "custom_feature_enabled": True,
                        }
                    )
                )
                subscribed.update(added)
            if removed:
                await socket.send(
                    json.dumps(
                        {
                            "operation": "unsubscribe",
                            "assets_ids": sorted(removed),
                            "custom_feature_enabled": True,
                        }
                    )
                )
                subscribed.difference_update(removed)
                for asset_id in removed:
                    self._asks.pop(asset_id, None)
                    self._best.pop(asset_id, None)

    async def _heartbeat(self, socket: Any) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(10.0)
            await socket.send("PING")

    async def _wait_for_tokens(self) -> None:
        while not self._stop.is_set() and not self._desired_tokens:
            self._subscriptions_changed.clear()
            await self._subscriptions_changed.wait()

    async def _run(self) -> None:
        backoff = 0.1
        while not self._stop.is_set():
            try:
                await self._wait_for_tokens()
                if self._stop.is_set():
                    return
                # Clear before taking the snapshot; set_tokens runs on the
                # same event loop, so a later update cannot be lost.
                self._subscriptions_changed.clear()
                subscribed = set(self._desired_tokens)
                async with websockets.connect(
                    self.url,
                    open_timeout=5,
                    ping_interval=None,
                    close_timeout=2,
                    max_queue=10_000,
                    compression=None,
                ) as socket:
                    await socket.send(
                        json.dumps(
                            {
                                "assets_ids": sorted(subscribed),
                                "type": "market",
                                "custom_feature_enabled": True,
                            }
                        )
                    )
                    self._connected = True
                    self._reconnects += 1
                    backoff = 0.1
                    logger.info("Polymarket CLOB feed connected (%d tokens)", len(subscribed))
                    subscription_task = asyncio.create_task(self._subscription_loop(socket, subscribed))
                    heartbeat_task = asyncio.create_task(self._heartbeat(socket))
                    try:
                        async for raw_message in socket:
                            if self._stop.is_set():
                                return
                            if raw_message == "PONG":
                                self._last_message_at = time.monotonic()
                                continue
                            self._last_message_at = time.monotonic()
                            try:
                                payload = json.loads(raw_message)
                            except (TypeError, json.JSONDecodeError):
                                continue
                            self.handle_message(payload)
                    finally:
                        subscription_task.cancel()
                        heartbeat_task.cancel()
                        await asyncio.gather(subscription_task, heartbeat_task, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Polymarket CLOB feed disconnected: %s", exc)
            finally:
                self._connected = False
                # Never serve data from a previous connection generation.
                # REST covers the short interval until fresh snapshots land.
                self._asks.clear()
                self._best.clear()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2.0, 2.0)
