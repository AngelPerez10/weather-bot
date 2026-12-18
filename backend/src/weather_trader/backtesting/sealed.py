"""Price a daily-temperature market against the moment its outcome was known.

Two triggers, both computed only from routine METAR reports already observed:

* ``seal`` -- the running extreme made the outcome certain (a bin already passed
  is a sure No; an open-ended top/bottom bin already reached is a sure Yes), or
  the local day ended;
* ``near`` -- after a local hour, the running extreme is still ``distance``
  degrees short of a bin that would need it to move further (a likely, not
  certain, No).

Fills come from real trade prints (``taker_only`` rows, one per fill): a BUY
print on our token is an ask someone took (taker liquidity), a SELL print is a
seller hitting a resting bid (maker liquidity). Prints are not an order book,
so every fill is capped by the print size times ``capture``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from weather_trader.market_data.fees import (
    LEGACY_WEATHER_TAKER_RATE,
    taker_fee_per_share,
    weather_taker_rate_at,
)
from weather_trader.weather.metar_settlement import (
    MetarReport,
    local_window,
    qualifying_reports,
    to_market_value,
)


@dataclass(frozen=True)
class MarketBin:
    lower: int | None
    upper: int | None
    kind: str  # "maximum" | "minimum"
    unit: str  # "C" | "F"

    def contains(self, value: int) -> bool:
        return (self.lower is None or value >= self.lower) and (
            self.upper is None or value <= self.upper
        )


@dataclass(frozen=True)
class Trigger:
    at: datetime
    outcome: str  # "Yes" | "No": the side we would buy
    kind: str  # "intraday_seal" | "end_of_day_seal" | "near"


@dataclass(frozen=True)
class TradePrint:
    timestamp: datetime
    token_id: str
    side: str  # taker side: "BUY" | "SELL"
    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class FillResult:
    shares: Decimal
    cost: Decimal
    fees: Decimal
    first_fill_at: datetime | None
    competitor_shares_before: Decimal


def _running(values: Iterable[tuple[datetime, int]], kind: str) -> list[tuple[datetime, int]]:
    out: list[tuple[datetime, int]] = []
    best: int | None = None
    for at, value in values:
        if best is None or (value > best if kind == "maximum" else value < best):
            best = value
        out.append((at, best))
    return out


def market_values(
    reports: Sequence[MetarReport], timezone: str, local_date: date, unit: str
) -> list[tuple[datetime, int]]:
    return [
        (report.observed_at, to_market_value(report.temperature_c, unit))
        for report in qualifying_reports(reports, timezone, local_date)
        if report.temperature_c is not None
    ]


def seal_trigger(
    values: Sequence[tuple[datetime, int]],
    bin_: MarketBin,
    day_end: datetime,
) -> Trigger | None:
    """First moment the outcome is certain from the reports seen so far."""

    running = _running(values, bin_.kind)
    for at, extreme in running:
        if bin_.kind == "maximum":
            if bin_.upper is not None and extreme > bin_.upper:
                return Trigger(at, "No", "intraday_seal")
            if bin_.upper is None and bin_.lower is not None and extreme >= bin_.lower:
                return Trigger(at, "Yes", "intraday_seal")
        else:
            if bin_.lower is not None and extreme < bin_.lower:
                return Trigger(at, "No", "intraday_seal")
            if bin_.lower is None and bin_.upper is not None and extreme <= bin_.upper:
                return Trigger(at, "Yes", "intraday_seal")
    if not running:
        return None
    final = running[-1][1]
    return Trigger(day_end, "Yes" if bin_.contains(final) else "No", "end_of_day_seal")


def near_trigger(
    values: Sequence[tuple[datetime, int]],
    bin_: MarketBin,
    timezone: str,
    *,
    min_local_hour: int,
    distance: int,
) -> Trigger | None:
    """First report after ``min_local_hour`` with the bin ``distance`` degrees away.

    Only bins the extreme has not reached yet qualify (a maximum below the
    bin's floor, a minimum above its ceiling); bins it already passed are
    seals, not bets, and are left to ``seal_trigger``.
    """

    zone = ZoneInfo(timezone)
    for at, extreme in _running(values, bin_.kind):
        if at.astimezone(zone).hour < min_local_hour:
            continue
        if bin_.kind == "maximum":
            if bin_.lower is not None and bin_.lower - extreme >= distance:
                return Trigger(at, "No", "near")
            if bin_.upper is not None and extreme > bin_.upper:
                return None  # already sealed
        else:
            if bin_.upper is not None and extreme - bin_.upper >= distance:
                return Trigger(at, "No", "near")
            if bin_.lower is not None and extreme < bin_.lower:
                return None
    return None


def taker_fee(price: Decimal) -> Decimal:
    return taker_fee_per_share(price, LEGACY_WEATHER_TAKER_RATE)


def simulate_fills(
    prints: Sequence[TradePrint],
    *,
    token_id: str,
    available_at: datetime,
    trigger_at: datetime,
    until: datetime,
    max_price: Decimal,
    budget: Decimal,
    capture: Decimal,
    mode: str,  # "taker" | "maker"
) -> FillResult:
    """Buy ``token_id`` from qualifying prints, cheapest-first in time order."""

    wanted_side = "BUY" if mode == "taker" else "SELL"
    shares = cost = fees = competitor = Decimal(0)
    first: datetime | None = None
    for row in sorted(prints, key=lambda item: item.timestamp):
        if row.token_id != token_id or row.side != wanted_side or row.price > max_price:
            continue
        if trigger_at <= row.timestamp < available_at:
            competitor += row.size
            continue
        if row.timestamp < available_at or row.timestamp > until:
            continue
        fee = (
            taker_fee_per_share(row.price, weather_taker_rate_at(row.timestamp))
            if mode == "taker" else Decimal(0)
        )
        unit_cost = row.price + fee
        remaining = budget - cost - fees
        if remaining <= 0:
            break
        take = min(row.size * capture, remaining / unit_cost)
        if take <= 0:
            continue
        shares += take
        cost += take * row.price
        fees += take * fee
        first = first or row.timestamp
    return FillResult(shares, cost, fees, first, competitor)


def settle_pnl(fill: FillResult, *, bought: str, winner: str) -> Decimal:
    payout = fill.shares if bought == winner else Decimal(0)
    return payout - fill.cost - fill.fees


def day_end(timezone: str, local_date: date) -> datetime:
    return local_window(timezone, local_date)[1]


def settlement_deadline(timezone: str, local_date: date) -> datetime:
    """Latest moment trading on the outcome can matter (next local day ends)."""

    return day_end(timezone, local_date) + timedelta(days=1)
