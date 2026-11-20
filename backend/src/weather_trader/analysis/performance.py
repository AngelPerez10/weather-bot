"""Offline performance analysis: does the model's probability match reality?

Pure functions, no network and no engine state. The CLI in
``tools/analyze_performance.py`` collects signals, resolves them against Gamma
and feeds the rows here. Nothing in this module can place or change an order.

Money and prices are parsed as ``Decimal``; interval statistics (Wilson, Brier)
use ``float`` because they are descriptive, not financial logic.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from weather_trader.discovery.gamma import parse_market_resolution
from weather_trader.market_data.fees import (
    LEGACY_WEATHER_TAKER_RATE,
    taker_fee_per_share,
    weather_taker_rate_at,
)

# Probability bins for the reliability table. The top bins are narrow on
# purpose: the bot only acts at >=0.80, where a 2-point error matters.
DEFAULT_EDGES: tuple[float, ...] = (0.0, 0.5, 0.7, 0.8, 0.9, 0.95, 0.98, 0.995, 1.0000001)

_UPPER = re.compile(r"or\s+(?:higher|above|more)", re.IGNORECASE)
_LOWER = re.compile(r"or\s+(?:below|lower|less)", re.IGNORECASE)
_BAND = re.compile(r"between\s+-?\d+\s*[-–]\s*-?\d+", re.IGNORECASE)


def bin_shape(title: str) -> str:
    """exact | band | upper | lower, read from the Polymarket question text."""
    if _UPPER.search(title):
        return "upper"
    if _LOWER.search(title):
        return "lower"
    if _BAND.search(title):
        return "band"
    return "exact"


def lane_of(title: str) -> str:
    lower = title.lower()
    if "lowest" in lower or "minimum" in lower:
        return "min"
    if "highest" in lower or "maximum" in lower:
        return "max"
    return "other"


def _decimal(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def local_hour(generated_at: object, timezone: object) -> int | None:
    """Hour of day (0-23) at the market's own station when the signal was made."""
    moment = parse_time(generated_at)
    if moment is None or not isinstance(timezone, str) or not timezone:
        return None
    try:
        return moment.astimezone(ZoneInfo(timezone)).hour
    except ZoneInfoNotFoundError:
        return None


def hour_bucket(hour: int | None) -> str:
    if hour is None:
        return "sin zona"
    if hour < 6:
        return "00-05"
    if hour < 10:
        return "06-09"
    if hour < 14:
        return "10-13"
    if hour < 18:
        return "14-17"
    return "18-23"


def resolution_from_payload(payload: Mapping[str, object]) -> dict[str, object] | None:
    """Winning outcome from a Gamma market payload, or None until it is final.

    Same rule the engine uses: closed, and exactly one outcome >= 0.999 with
    every other <= 0.001. Anything provisional or ambiguous stays unresolved so
    it never pollutes the statistics.
    """

    result = parse_market_resolution(payload)
    if not result.resolved:
        return None
    winner = next(label for label, price in result.outcome_prices.items() if price >= Decimal("0.999"))
    return {"market_id": result.market_id, "winner": winner.title()}


def dedupe_hourly(rows: Iterable[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Keep the latest signal per token per UTC hour.

    The engine re-emits a signal for the same token every cycle; counting each
    one would weigh a market by how long it stayed on the board.
    """
    latest: dict[tuple[str, str], tuple[datetime, Mapping[str, object]]] = {}
    for row in rows:
        moment = parse_time(row.get("generated_at"))
        if moment is None:
            continue
        key = (str(row.get("token_id") or row.get("market_id")), moment.strftime("%Y-%m-%dT%H"))
        current = latest.get(key)
        if current is None or moment > current[0]:
            latest[key] = (moment, row)
    return [item[1] for item in sorted(latest.values(), key=lambda item: item[0])]


@dataclass(frozen=True)
class Outcome:
    """One resolved signal: what the model said, what it cost, what happened."""

    row: Mapping[str, object]
    probability: float
    ask: Decimal | None
    won: bool

    @property
    def fee(self) -> Decimal:
        if self.ask is None:
            return Decimal(0)
        rate = _decimal(self.row.get("taker_fee_rate"))
        if rate is None or not Decimal(0) <= rate <= Decimal(1):
            at = parse_time(self.row.get("generated_at"))
            rate = weather_taker_rate_at(at) if at is not None else LEGACY_WEATHER_TAKER_RATE
        return taker_fee_per_share(self.ask, rate)

    @property
    def per_share_pnl(self) -> Decimal | None:
        """Profit of buying one share at the recorded ask and holding to payout."""
        if self.ask is None or self.ask <= 0 or self.ask >= 1:
            return None
        return (Decimal(1) if self.won else Decimal(0)) - self.ask - self.fee


def join_outcomes(
    signals: Iterable[Mapping[str, object]], winners: Mapping[str, str]
) -> list[Outcome]:
    outcomes: list[Outcome] = []
    for row in signals:
        winner = winners.get(str(row.get("market_id")))
        probability = _decimal(row.get("model_probability"))
        outcome = row.get("outcome")
        if winner is None or probability is None or not isinstance(outcome, str):
            continue
        outcomes.append(
            Outcome(
                row=row,
                probability=float(probability),
                ask=_decimal(row.get("ask_price")),
                won=winner.casefold() == outcome.casefold(),
            )
        )
    return outcomes


def wilson_interval(wins: float, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson interval for a hit rate; wide on purpose for small samples."""
    if total <= 0:
        return (0.0, 1.0)
    p = wins / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


@dataclass(frozen=True)
class GroupStats:
    label: str
    n: int
    wins: int
    mean_probability: float
    priced: int
    roi: float | None  # flat 1-share stakes, fees included, over priced rows
    low: float
    high: float
    weather_events: int = 0

    @property
    def hit_rate(self) -> float:
        return self.wins / self.n if self.n else 0.0

    @property
    def gap(self) -> float:
        """Observed minus claimed. Negative means the model was overconfident."""
        return self.hit_rate - self.mean_probability


def summarize(label: str, outcomes: Sequence[Outcome]) -> GroupStats:
    n = len(outcomes)
    wins = sum(1 for item in outcomes if item.won)
    pnls = [item.per_share_pnl for item in outcomes]
    cost = [
        item.ask + item.fee for item, pnl in zip(outcomes, pnls, strict=True)
        if pnl is not None and item.ask is not None
    ]
    total_cost = sum(cost, Decimal(0))
    total_pnl = sum((pnl for pnl in pnls if pnl is not None), Decimal(0))
    # Hourly repeats and adjacent outcomes from a station's daily extreme do
    # not provide independent observations. Use the event count as the sample
    # size for a conservative approximate interval around the quoted hit rate.
    weather_events = len({
        (item.row.get("station_id") or item.row.get("city") or item.row.get("market_id"),
         item.row.get("target_date"), lane_of(str(item.row.get("title", ""))))
        for item in outcomes
    })
    low, high = wilson_interval(wins / n * weather_events if n else 0, weather_events)
    return GroupStats(
        label=label,
        n=n,
        wins=wins,
        mean_probability=(sum(item.probability for item in outcomes) / n) if n else 0.0,
        priced=len(cost),
        roi=float(total_pnl / total_cost) if total_cost > 0 else None,
        low=low,
        high=high,
        weather_events=weather_events,
    )


def group_by(
    outcomes: Iterable[Outcome], key: Callable[[Outcome], str]
) -> list[GroupStats]:
    buckets: dict[str, list[Outcome]] = defaultdict(list)
    for item in outcomes:
        buckets[key(item)].append(item)
    return [summarize(label, items) for label, items in sorted(buckets.items())]


def reliability(
    outcomes: Sequence[Outcome], edges: Sequence[float] = DEFAULT_EDGES
) -> list[GroupStats]:
    """Claimed probability vs observed frequency, by probability bin."""
    stats: list[GroupStats] = []
    for lo, hi in pairwise(edges):
        members = [item for item in outcomes if lo <= item.probability < hi]
        if members:
            top = min(hi, 1.0)
            stats.append(summarize(f"{lo * 100:.1f}-{top * 100:.1f}%", members))
    return stats


def brier(outcomes: Sequence[Outcome]) -> float | None:
    if not outcomes:
        return None
    return sum((item.probability - (1.0 if item.won else 0.0)) ** 2 for item in outcomes) / len(
        outcomes
    )


def paired_brier(outcomes: Sequence[Outcome], field: str) -> tuple[int, float, float] | None:
    pairs = [
        (item, float(value)) for item in outcomes
        if (value := _decimal(item.row.get(field))) is not None and 0 <= value <= 1
    ]
    if not pairs:
        return None
    return (
        len(pairs),
        sum((item.probability - int(item.won)) ** 2 for item, _ in pairs) / len(pairs),
        sum((value - int(item.won)) ** 2 for item, value in pairs) / len(pairs),
    )


def by_reason(outcomes: Iterable[Outcome]) -> list[GroupStats]:
    """Every rejection reason: what the signals it blocked actually did.

    A reason that blocks mostly winners is costing money; one that blocks
    mostly losers is earning its keep. A signal with several reasons counts in
    each, so the rows overlap by design.
    """
    buckets: dict[str, list[Outcome]] = defaultdict(list)
    for item in outcomes:
        if item.row.get("allowed") is True:
            continue
        reasons = item.row.get("reasons")
        if not isinstance(reasons, list):
            continue
        for reason in {str(code) for code in reasons}:
            buckets[reason].append(item)
    return sorted(
        (summarize(reason, items) for reason, items in buckets.items()),
        key=lambda stats: stats.n,
        reverse=True,
    )


def blocker_signature(row: Mapping[str, object]) -> tuple[str, ...]:
    """The sorted set of reasons that blocked a signal (empty if none)."""
    reasons = row.get("reasons")
    if not isinstance(reasons, list):
        return ()
    return tuple(sorted({str(code) for code in reasons}))


def near_misses(
    rows: Iterable[Mapping[str, object]], max_blockers: int = 2
) -> dict[tuple[str, ...], list[Mapping[str, object]]]:
    """Blocked signals with a positive net edge, grouped by what blocked them.

    Only the favoured side (model probability >= 0.5) with a positive net edge
    counts: those are the signals a looser rule could turn into bets. Signals
    held back by many gates are not near misses, so they are left out. The
    result answers "which gate, if relaxed, would add how many bets"; whether
    relaxing it is safe is a separate question the hit rate answers.
    """
    groups: dict[tuple[str, ...], list[Mapping[str, object]]] = defaultdict(list)
    for row in rows:
        if row.get("allowed") is True:
            continue
        probability = _decimal(row.get("model_probability"))
        edge = _decimal(row.get("net_edge"))
        if probability is None or edge is None or probability < Decimal("0.5") or edge <= 0:
            continue
        signature = blocker_signature(row)
        if 0 < len(signature) <= max_blockers:
            groups[signature].append(row)
    return dict(sorted(groups.items(), key=lambda item: len(item[1]), reverse=True))
