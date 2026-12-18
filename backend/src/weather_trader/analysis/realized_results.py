"""Realized performance for the retained paper closes, including partial sales."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_CEILING, Decimal

from pydantic import BaseModel

from weather_trader.paper.models import PaperClosedTrade

ZERO = Decimal(0)


class CityPerformance(BaseModel):
    city: str
    closes: int
    wins: int
    losses: int
    net: Decimal
    cost: Decimal
    fees: Decimal
    return_percent: Decimal | None


class LossReview(BaseModel):
    trade_id: str
    city: str
    station: str
    side: str
    closed_at: datetime
    entry: Decimal
    exit: Decimal
    fees: Decimal
    net: Decimal
    reason: str
    category: str
    average_wins_to_recover: int | None


class Performance(BaseModel):
    closes: int
    net: Decimal
    fees: Decimal
    gross_profit: Decimal
    gross_loss: Decimal
    average_win: Decimal | None
    average_loss: Decimal | None
    profit_factor: Decimal | None
    max_drawdown: Decimal
    cities: list[CityPerformance]
    losses: list[LossReview]


def _category(trade: PaperClosedTrade) -> str:
    if trade.pnl + trade.entry_fee + trade.exit_fee >= 0:
        return "fees"
    if trade.reason == "market_resolution_loss":
        return "settlement"
    if trade.reason.startswith("stop_loss"):
        return "stop"
    if trade.reason.startswith("forecast_"):
        return "forecast_exit"
    return "other"


def performance(closes: Sequence[PaperClosedTrade]) -> Performance:
    grouped: dict[str, list[PaperClosedTrade]] = defaultdict(list)
    profit = losses = high = drawdown = net = fees = ZERO
    count_wins = 0
    losers: list[PaperClosedTrade] = []
    for trade in sorted(closes, key=lambda t: t.closed_at):
        grouped[trade.city.strip() or "Sin ciudad"].append(trade)
        net += trade.pnl
        fees += trade.entry_fee + trade.exit_fee
        high = max(high, net)
        drawdown = max(drawdown, high - net)
        if trade.pnl > 0:
            count_wins += 1
            profit += trade.pnl
        elif trade.pnl < 0:
            losers.append(trade)
            losses -= trade.pnl
    average_win = profit / count_wins if count_wins else None
    cities = []
    for city, trades in grouped.items():
        # entry_average already includes the allocated entry fee. Neither
        # entry nor exit fees are deducted twice from the recorded P&L.
        cost = sum((trade.entry_average * trade.shares for trade in trades), ZERO)
        result = sum((trade.pnl for trade in trades), ZERO)
        cities.append(
            CityPerformance(
                city=city,
                closes=len(trades),
                wins=sum(t.pnl > 0 for t in trades),
                losses=sum(t.pnl < 0 for t in trades),
                cost=cost,
                net=result,
                fees=sum((t.entry_fee + t.exit_fee for t in trades), ZERO),
                return_percent=result * 100 / cost if cost > 0 else None,
            )
        )
    return Performance(
        closes=len(closes),
        net=net,
        fees=fees,
        gross_profit=profit,
        gross_loss=losses,
        profit_factor=profit / losses if losses else None,
        max_drawdown=drawdown,
        average_win=average_win,
        average_loss=losses / len(losers) if losers else None,
        cities=sorted(cities, key=lambda item: (-item.net, item.city)),
        losses=[
            LossReview(
                trade_id=t.trade_id,
                city=t.city,
                station=t.station_id,
                side=t.outcome,
                closed_at=t.closed_at,
                entry=t.entry_average,
                exit=t.exit_price,
                net=t.pnl,
                fees=t.entry_fee + t.exit_fee,
                reason=t.reason,
                category=_category(t),
                average_wins_to_recover=(
                    int((-t.pnl / average_win).to_integral_value(rounding=ROUND_CEILING))
                    if average_win
                    else None
                ),
            )
            for t in reversed(losers[-50:])
        ],
    )
