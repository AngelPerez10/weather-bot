from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from weather_trader.market_data import LocalOrderBook


@dataclass(frozen=True)
class PaperFill:
    token_id: str
    price: Decimal
    shares: Decimal
    notional: Decimal
    fee: Decimal


@dataclass(frozen=True)
class PaperOrderResult:
    requested_shares: Decimal
    filled_shares: Decimal
    remaining_shares: Decimal
    fills: tuple[PaperFill, ...]


class PaperExecutionSimulator:
    """Deterministic taker simulation; it never creates an exchange order."""

    def __init__(self, fee_rate: Decimal = Decimal(0)) -> None:
        if fee_rate < 0:
            raise ValueError("fee_rate cannot be negative")
        self._fee_rate = fee_rate

    def buy(
        self, book: LocalOrderBook, shares: Decimal, max_price: Decimal
    ) -> PaperOrderResult:
        if not book.synchronized:
            raise ValueError("Cannot simulate from a desynchronized order book")
        if shares <= 0:
            raise ValueError("shares must be positive")
        remaining = shares
        fills: list[PaperFill] = []
        for price in sorted(book.asks):
            if price > max_price or remaining == 0:
                break
            quantity = min(remaining, book.asks[price])
            notional = price * quantity
            fills.append(
                PaperFill(
                    book.token_id, price, quantity, notional, notional * self._fee_rate
                )
            )
            remaining -= quantity
        return PaperOrderResult(shares, shares - remaining, remaining, tuple(fills))
