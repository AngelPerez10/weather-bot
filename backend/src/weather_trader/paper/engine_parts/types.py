"""Inputs and internal records of the paper engine."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec
from weather_trader.market_data import LocalOrderBook
from weather_trader.paper.models import PaperOrder
from weather_trader.signals.temperature_market import QuestionTemperatureRange
from weather_trader.weather import EnsembleExtremeForecast


@dataclass(frozen=True)
class StationExtrema:
    station_id: str
    local_date: date
    maximum_celsius: Decimal
    minimum_celsius: Decimal
    latest_received_at: datetime
    latest_temperature_celsius: Decimal | None = None
    # The provider fetch time proves when the bot learned the data, while the
    # observation timestamp proves how current the underlying station report
    # really is. Entry freshness must use the latter so re-downloading an old
    # METAR cannot make stale weather look new.
    latest_observed_at: datetime | None = None
    latest_provider_received_at: datetime | None = None
    latest_source: str | None = None
    # Last time the source was polled and still reported this observation, as
    # opposed to when the report first arrived. Hourly feeds keep one report for
    # up to an hour, so first-arrival ages out even while the poll loop is
    # healthy. Only the primary-source *fetch* gate may use this; entry
    # freshness stays on latest_observed_at per the note above.
    latest_confirmed_at: datetime | None = None
    # Newest row of ANY feed for this station-day, used only to judge whether
    # the station is still reporting. Routine-METAR markets keep their value,
    # source and arrival on the routine AWC row (no other feed can tell a
    # SPECI apart), but judging freshness by that hourly row alone made every
    # routine market "stale" for minutes each hour (2026-11-23 review).
    freshness_observed_at: datetime | None = None


@dataclass(frozen=True)
class PaperCandidate:
    market: DiscoveredMarket
    spec: ResolutionSpec
    represented: QuestionTemperatureRange
    extrema: StationExtrema
    token_id: str
    book: LocalOrderBook
    forecast: EnsembleExtremeForecast | None = None
    # Exact Daily Observations evidence from the URL named in the contract.
    # Secondary METAR data remains valuable for speed, but cannot manufacture
    # monotonic certainty when the contractual table disagrees.
    primary_extrema: StationExtrema | None = None
    # Independent secondary feeds are kept separate. Combining their rows into
    # one daily extreme would make one source look like corroboration by two.
    secondary_extrema: tuple[StationExtrema, ...] = ()
    outcome: Literal["Yes", "No"] = "No"
    tick_size: Decimal = Decimal("0.01")
    min_order_size: Decimal = Decimal(5)
    # (local_date, maximum_celsius, minimum_celsius) for the station's recent
    # completed days, newest first, never including the market's own day.
    # Advisory for the probabilistic lane only -- see
    # `_recent_history_contradicts_no`.
    recent_daily_extremes: tuple[tuple[date, Decimal, Decimal], ...] = ()
    source_verified_until: datetime | None = None

    def contract_fingerprint(self) -> str:
        """Bind a pending order to its exact rules, question, outcome and source."""
        fields = (
            self.market.market_id,
            self.market.condition_id,
            self.market.question,
            self.spec.rules_hash,
            self.spec.resolution_source,
            self.spec.station_id,
            self.spec.timezone,
            str(self.spec.local_date),
            self.spec.unit,
            self.outcome,
            self.token_id,
        )
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    def source_unverified(self, now: datetime) -> bool:
        # The online runtime attaches a deadline (already expired on failure).
        # Offline replays with no verifier continue to use the spec's own rules.
        return self.source_verified_until is not None and now >= self.source_verified_until


@dataclass(frozen=True)
class _BurstBookObservation:
    observed_at: datetime
    event_id: str
    best_bid: Decimal | None
    best_ask: Decimal | None
    exit_queue: Decimal


@dataclass(frozen=True)
class _PassiveBurstFeatures:
    context_key: str = "w0-d0-b0-q0-s0"
    weather_recent: bool = False
    ask_discount: Decimal = Decimal(0)
    buy_acceleration: Decimal = Decimal(0)
    exit_queue_reduction: Decimal = Decimal(0)
    sibling_moves: int = 0


class _VersionedOrders(dict[str, "PaperOrder"]):
    """Order book that counts its own mutations.

    The engine never drops a terminal order, so this dict grows for the life
    of the process (8,354 entries by 2026-09-06). `_reserved_for_orders` scans
    all of it and is reached once per *candidate* via `_available_to_deploy`
    inside `_signal` -- roughly 18M operations per full 2,156-candidate sweep,
    which the profiler measured as the dominant cost on a process pegged at
    96% of a core. Caching that scan is only safe if invalidation cannot be
    forgotten, so the counter lives here, at the single point every write goes
    through, rather than in seven separate call sites.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.version = 0

    def __setitem__(self, key: str, value: PaperOrder) -> None:
        self.version += 1
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        self.version += 1
        super().__delitem__(key)
