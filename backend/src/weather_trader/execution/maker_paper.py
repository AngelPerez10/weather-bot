from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class PaperMakerOrder:
    client_order_id: str
    token_id: str
    limit_price: Decimal
    original_shares: Decimal
    remaining_shares: Decimal
    queue_ahead_shares: Decimal
    submitted_at: datetime
    active_at: datetime
    cancelled: bool = False


@dataclass(frozen=True)
class MakerFill:
    client_order_id: str
    filled_at: datetime
    price: Decimal
    shares: Decimal
    fee: Decimal


class PaperMakerSimulator:
    """Queue-aware maker simulation. It never assumes a resting limit order fills."""

    def __init__(
        self,
        latency: timedelta = timedelta(milliseconds=150),
        fee_rate: Decimal = Decimal(0),
    ) -> None:
        self._latency = latency
        self._fee_rate = fee_rate

    def place(
        self,
        *,
        signal_id: str,
        token_id: str,
        limit_price: Decimal,
        shares: Decimal,
        queue_ahead_shares: Decimal,
        submitted_at: datetime,
    ) -> PaperMakerOrder:
        if (
            shares <= 0
            or queue_ahead_shares < 0
            or not Decimal(0) < limit_price < Decimal(1)
        ):
            raise ValueError("Invalid paper maker order")
        identity = f"{signal_id}|{token_id}|BUY|{limit_price}|{shares}"
        client_order_id = hashlib.sha256(identity.encode()).hexdigest()[:32]
        return PaperMakerOrder(
            client_order_id,
            token_id,
            limit_price,
            shares,
            shares,
            queue_ahead_shares,
            submitted_at,
            submitted_at + self._latency,
        )

    def apply_aggressive_sell(
        self,
        order: PaperMakerOrder,
        *,
        traded_at: datetime,
        volume_at_price: Decimal,
    ) -> tuple[PaperMakerOrder, MakerFill | None]:
        if (
            order.cancelled
            or order.remaining_shares == 0
            or traded_at < order.active_at
        ):
            return order, None
        queue_consumed = min(order.queue_ahead_shares, volume_at_price)
        executable = max(Decimal(0), volume_at_price - queue_consumed)
        filled = min(order.remaining_shares, executable)
        updated = replace(
            order,
            queue_ahead_shares=order.queue_ahead_shares - queue_consumed,
            remaining_shares=order.remaining_shares - filled,
        )
        if filled == 0:
            return updated, None
        notional = filled * order.limit_price
        return updated, MakerFill(
            order.client_order_id,
            traded_at,
            order.limit_price,
            filled,
            notional * self._fee_rate,
        )

    @staticmethod
    def cancel(order: PaperMakerOrder) -> PaperMakerOrder:
        return replace(order, cancelled=True)

    @staticmethod
    def settlement_pnl(fills: list[MakerFill], won: bool) -> Decimal:
        shares = sum((fill.shares for fill in fills), Decimal(0))
        costs = sum((fill.price * fill.shares + fill.fee for fill in fills), Decimal(0))
        return shares - costs if won else -costs
