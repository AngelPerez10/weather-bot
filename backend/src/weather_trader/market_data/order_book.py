from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from time import time
from typing import Any


class OrderBookDesynchronizedError(RuntimeError):
    """A delta arrived before a snapshot; callers must wait for a fresh book event."""


@dataclass
class LocalOrderBook:
    token_id: str
    bids: dict[Decimal, Decimal] = field(default_factory=dict)
    asks: dict[Decimal, Decimal] = field(default_factory=dict)
    snapshot_hash: str | None = None
    timestamp_ms: int | None = None
    received_at_ms: int | None = None
    # A quiet order book does not emit mutations. The runtime can renew this
    # timestamp after a healthy WebSocket heartbeat without pretending that a
    # price update occurred.
    validated_at_ms: int | None = None
    synchronized: bool = False
    tick_size: Decimal = Decimal("0.01")
    min_order_size: Decimal = Decimal(5)
    last_trade_price: Decimal | None = None

    @property
    def best_bid(self) -> Decimal | None:
        return max(self.bids, default=None)

    @property
    def best_ask(self) -> Decimal | None:
        return min(self.asks, default=None)

    @property
    def spread(self) -> Decimal | None:
        return (
            self.best_ask - self.best_bid
            if self.best_bid is not None and self.best_ask is not None
            else None
        )

    def cumulative_depth(self, side: str, levels: int | None = None) -> Decimal:
        book = self.bids if side.upper() == "BUY" else self.asks
        prices = sorted(book, reverse=side.upper() == "BUY")
        selected = prices if levels is None else prices[:levels]
        return sum((book[price] for price in selected), Decimal(0))

    def bid_depth_at_or_above(self, price: Decimal) -> Decimal:
        """Return immediately executable bid depth at or above ``price``."""

        return sum(
            (size for level, size in self.bids.items() if level >= price),
            Decimal(0),
        )

    def ask_depth_between(self, minimum: Decimal, maximum: Decimal) -> Decimal:
        """Return immediately executable ask depth inside an entry range."""

        return sum(
            (size for level, size in self.asks.items() if minimum <= level <= maximum),
            Decimal(0),
        )

    def ask_depth_at_or_below(self, price: Decimal) -> Decimal:
        """Return visible maker liquidity queued at or ahead of ``price``."""

        return sum(
            (size for level, size in self.asks.items() if level <= price),
            Decimal(0),
        )

    def ask_depth_at_price(self, price: Decimal) -> Decimal:
        """Return visible asks at the exact price level.

        A resting sell at 0.99 only queues behind other sells priced at
        exactly 0.99.  Asks below 0.99 would execute first and therefore are
        not FIFO queue ahead for our 0.99 order.
        """

        return self.asks.get(price, Decimal(0))

    def clone(self) -> LocalOrderBook:
        """Copy mutable book state for synthetic-liquidity calculations."""

        return LocalOrderBook(
            token_id=self.token_id,
            bids=dict(self.bids),
            asks=dict(self.asks),
            snapshot_hash=self.snapshot_hash,
            timestamp_ms=self.timestamp_ms,
            received_at_ms=self.received_at_ms,
            validated_at_ms=self.validated_at_ms,
            synchronized=self.synchronized,
            tick_size=self.tick_size,
            min_order_size=self.min_order_size,
            last_trade_price=self.last_trade_price,
        )

    def average_buy_price(self, shares: Decimal) -> Decimal | None:
        if shares <= 0:
            raise ValueError("shares must be positive")
        remaining = shares
        cost = Decimal(0)
        for price in sorted(self.asks):
            quantity = min(remaining, self.asks[price])
            cost += quantity * price
            remaining -= quantity
            if remaining == 0:
                return cost / shares
        return None

    def expected_buy_slippage(self, shares: Decimal) -> Decimal | None:
        average = self.average_buy_price(shares)
        best = self.best_ask
        return average - best if average is not None and best is not None else None

    def imbalance(self, levels: int = 5) -> Decimal | None:
        bid_depth = self.cumulative_depth("BUY", levels)
        ask_depth = self.cumulative_depth("SELL", levels)
        total = bid_depth + ask_depth
        return (bid_depth - ask_depth) / total if total else None

    def apply(self, message: dict[str, Any]) -> None:
        event_type = message.get("event_type")
        if event_type == "book":
            self._apply_snapshot(message)
        elif event_type == "price_change":
            self._apply_changes(message)
        if self.synchronized:
            # Exchange timestamps describe the last book mutation and may be
            # old even when a REST snapshot was fetched this millisecond. Track
            # receipt separately so a verified resting order remains usable.
            received_at_ms = int(time() * 1000)
            self.received_at_ms = received_at_ms
            self.validated_at_ms = received_at_ms

    def _apply_snapshot(self, message: dict[str, Any]) -> None:
        if str(message.get("asset_id")) != self.token_id:
            return
        self.bids = self._levels(message.get("bids", []))
        self.asks = self._levels(message.get("asks", []))
        self.snapshot_hash = str(message.get("hash")) if message.get("hash") else None
        self.timestamp_ms = self._timestamp(message)
        self.synchronized = True

    def _apply_changes(self, message: dict[str, Any]) -> None:
        if not self.synchronized:
            raise OrderBookDesynchronizedError(
                "Price change received before order-book snapshot"
            )
        timestamp = self._timestamp(message)
        if (
            timestamp is not None
            and self.timestamp_ms is not None
            and timestamp < self.timestamp_ms
        ):
            self.synchronized = False
            raise OrderBookDesynchronizedError("Out-of-order order-book update")
        for change in message.get("price_changes", []):
            if str(change.get("asset_id")) != self.token_id:
                continue
            side = str(change.get("side", "")).upper()
            if side not in {"BUY", "SELL"}:
                continue
            price, size = self._decimal(change.get("price")), self._decimal(
                change.get("size")
            )
            levels = self.bids if side == "BUY" else self.asks
            if size == 0:
                levels.pop(price, None)
            else:
                levels[price] = size
        self.timestamp_ms = timestamp

    @classmethod
    def _levels(cls, levels: Any) -> dict[Decimal, Decimal]:
        return {
            cls._decimal(level["price"]): cls._decimal(level["size"])
            for level in levels
            if cls._decimal(level["size"]) > 0
        }

    @staticmethod
    def _decimal(value: Any) -> Decimal:
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError) as error:
            raise ValueError(f"Invalid CLOB decimal: {value!r}") from error

    @staticmethod
    def _timestamp(message: dict[str, Any]) -> int | None:
        try:
            return int(message["timestamp"])
        except (KeyError, TypeError, ValueError):
            return None


def merge_complementary_liquidity(
    no_book: LocalOrderBook, yes_book: LocalOrderBook
) -> None:
    """Project executable complete-set liquidity onto both outcome books."""

    for yes_price, size in yes_book.bids.items():
        no_price = Decimal(1) - yes_price
        if Decimal(0) < no_price < Decimal(1) and size > 0:
            no_book.asks[no_price] = max(no_book.asks.get(no_price, Decimal(0)), size)
    for no_price, size in no_book.bids.items():
        yes_price = Decimal(1) - no_price
        if Decimal(0) < yes_price < Decimal(1) and size > 0:
            yes_book.asks[yes_price] = max(
                yes_book.asks.get(yes_price, Decimal(0)), size
            )
    for yes_price, size in yes_book.asks.items():
        no_price = Decimal(1) - yes_price
        if Decimal(0) < no_price < Decimal(1) and size > 0:
            no_book.bids[no_price] = max(no_book.bids.get(no_price, Decimal(0)), size)
    for no_price, size in no_book.asks.items():
        yes_price = Decimal(1) - no_price
        if Decimal(0) < yes_price < Decimal(1) and size > 0:
            yes_book.bids[yes_price] = max(
                yes_book.bids.get(yes_price, Decimal(0)), size
            )
