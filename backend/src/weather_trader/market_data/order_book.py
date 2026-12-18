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
    # A feed can deliver several price changes in a single millisecond with
    # the same snapshot hash. Clones retain identity until the next mutation.
    revision: object = field(default_factory=object, repr=False, compare=False)
    epoch: str | None = None
    sequence: int | None = None

    @property
    def best_bid(self) -> Decimal | None:
        return max(self.bids, default=None)

    @property
    def best_ask(self) -> Decimal | None:
        return min(self.asks, default=None)

    @property
    def spread(self) -> Decimal | None:
        bid, ask = self.best_bid, self.best_ask
        return ask - bid if bid is not None and ask is not None else None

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
            epoch=self.epoch,
            sequence=self.sequence,
            received_at_ms=self.received_at_ms,
            validated_at_ms=self.validated_at_ms,
            synchronized=self.synchronized,
            tick_size=self.tick_size,
            min_order_size=self.min_order_size,
            last_trade_price=self.last_trade_price,
            revision=self.revision,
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
        if event_type == "book" and str(message.get("asset_id")) != self.token_id:
            return
        if event_type not in {"book", "price_change"}:
            return
        try:
            if event_type == "book":
                applied = self._apply_snapshot(message)
            else:
                applied = self._apply_changes(message)
        except (KeyError, TypeError, ValueError, InvalidOperation, OrderBookDesynchronizedError):
            self.synchronized = False
            raise
        if applied:
            self.revision = object()
            # Duplicates must not renew a stale price or reset its arrival time.
            self.received_at_ms = self.validated_at_ms = int(time() * 1000)

    @staticmethod
    def _cursor(data: dict[str, Any]) -> tuple[str | None, int | None]:
        epoch, seq = data.get("epoch"), data.get("seq")
        if seq is None:
            return None, None
        if (
            not isinstance(epoch, str)
            or not epoch
            or not isinstance(seq, int)
            or isinstance(seq, bool)
            or seq < 0
        ):
            raise OrderBookDesynchronizedError("Invalid order-book sequence")
        return epoch, seq

    def _apply_snapshot(self, message: dict[str, Any]) -> bool:
        epoch, seq = self._cursor(message)
        if (
            self.synchronized
            and epoch == self.epoch
            and self.sequence is not None
            and seq is not None
            and seq < self.sequence
        ):
            return False
        self.bids = self._levels(message["bids"])
        self.asks = self._levels(message["asks"])
        self.snapshot_hash = str(message.get("hash")) if message.get("hash") else None
        self.timestamp_ms = self._timestamp(message)
        self.epoch, self.sequence = epoch, seq
        self.synchronized = True
        return True

    def _apply_changes(self, message: dict[str, Any]) -> bool:
        if not self.synchronized:
            raise OrderBookDesynchronizedError("Price change received before order-book snapshot")
        timestamp = self._timestamp(message)
        applied = False
        for change in message.get("price_changes", []):
            if not isinstance(change, dict):
                raise TypeError("Invalid CLOB price change")
            if str(change.get("asset_id")) != self.token_id:
                continue
            epoch, seq = self._cursor(change)
            if self.sequence is not None:
                if self.epoch != epoch or seq is None:
                    raise OrderBookDesynchronizedError("Order-book publisher changed")
                if seq <= self.sequence:
                    continue
                if seq != self.sequence + 1:
                    raise OrderBookDesynchronizedError("Missed order-book change")
            elif (
                timestamp is not None
                and self.timestamp_ms is not None
                and timestamp < self.timestamp_ms
            ):
                raise OrderBookDesynchronizedError("Out-of-order order-book update")
            side = str(change.get("side", "")).upper()
            if side not in {"BUY", "SELL"}:
                raise ValueError("Invalid CLOB side")
            price, size = self._level(change)
            levels = self.bids if side == "BUY" else self.asks
            if size == 0:
                levels.pop(price, None)
            else:
                levels[price] = size
            self.epoch, self.sequence = epoch, seq
            applied = True
        if applied:
            self.timestamp_ms = timestamp
        return applied

    @classmethod
    def _levels(cls, levels: Any) -> dict[Decimal, Decimal]:
        if not isinstance(levels, list):
            raise TypeError("Invalid CLOB levels")
        return {price: size for price, size in map(cls._level, levels) if size > 0}

    @staticmethod
    def _level(level: dict[str, Any]) -> tuple[Decimal, Decimal]:
        try:
            price, size = Decimal(str(level["price"])), Decimal(str(level["size"]))
        except (InvalidOperation, ValueError) as error:
            raise ValueError("Invalid CLOB decimal") from error
        # A 1.00 ask can bound an otherwise executable 0.99 bid. Entry
        # ceilings and tick checks are separate from the snapshot's domain.
        if not price.is_finite() or not size.is_finite() or not 0 < price <= 1 or size < 0:
            raise ValueError("Invalid CLOB price or size")
        return price, size

    @staticmethod
    def _timestamp(message: dict[str, Any]) -> int | None:
        try:
            return int(message["timestamp"])
        except (KeyError, TypeError, ValueError):
            return None


# Built once. These are compared against every price level of every book on
# every market update, and rebuilding them per iteration showed up as a
# measurable share of the reactor's CPU.
_ZERO = Decimal(0)
_ONE = Decimal(1)


def merge_complementary_liquidity(no_book: LocalOrderBook, yes_book: LocalOrderBook) -> None:
    """Project executable complete-set liquidity onto both outcome books."""

    for source, target in (
        (yes_book.bids, no_book.asks),
        (no_book.bids, yes_book.asks),
        (yes_book.asks, no_book.bids),
        (no_book.asks, yes_book.bids),
    ):
        for price, size in source.items():
            mirrored = _ONE - price
            if _ZERO < mirrored < _ONE and size > 0:
                existing = target.get(mirrored)
                if existing is None or size > existing:
                    target[mirrored] = size
