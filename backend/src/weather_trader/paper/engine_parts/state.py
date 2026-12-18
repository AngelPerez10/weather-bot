"""Every attribute the engine layers share."""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal

from weather_trader.config import Settings
from weather_trader.market_data import MarketTrade
from weather_trader.paper.analytics import PaperAnalytics
from weather_trader.paper.engine_parts.types import (
    _BurstBookObservation,
    _PassiveBurstFeatures,
    _VersionedOrders,
)
from weather_trader.paper.models import PaperClosedTrade, PaperPosition, PaperSignal
from weather_trader.signals.gate import EntrySignalGate
from weather_trader.signals.intraday_model import IntradayMaximumNoModel


class EngineState:
    """Every attribute the engine layers share."""

    model_version = "official-observation-cross-v6"

    # Fixed per-share penalties charged in every SignalInput (see the
    # `signal_input = SignalInput(...)` construction below) -- named here so
    # `_sealed_maker_ceiling` can predict the same gate's net-edge margin
    # instead of drifting from it.
    _SIGNAL_ADVERSE_SELECTION_PENALTY = Decimal("0.001")
    _SIGNAL_DATA_UNCERTAINTY_PENALTY = Decimal("0.002")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._gate = EntrySignalGate(
            min_probability=settings.paper_min_probability,
            min_edge=settings.paper_min_edge,
            max_weather_age_seconds=settings.paper_weather_max_age_seconds,
        )
        self._high_confidence_gate = EntrySignalGate(
            min_probability=settings.paper_high_confidence_min_probability,
            min_edge=settings.paper_high_confidence_min_net_edge,
            max_weather_age_seconds=settings.paper_weather_max_age_seconds,
        )
        # Every other lane waits for near-total certainty (99%+), which puts
        # every fill in direct competition with patient capital in an
        # already-decided book -- diagnosed on the VPS 2026-09-04: 12/12
        # sealed orders pinned at their price ceiling for 10+ hours with zero
        # fills, because other resting bids already sat above it. This gate
        # is deliberately looser (default: 80% probability, 5% minimum edge,
        # vs. 94%/2.5% general and 99%/1% near-certain) so the probabilistic
        # lane can act on the forecast's speed advantage *before* the market
        # has priced it in, instead of only confirming what everyone already
        # agrees on. It trades win rate for edge per trade and volume; sized
        # separately and smaller (paper_probabilistic_entry_max_order_notional)
        # because it is a real bet, not a physical fact yet.
        self._probabilistic_gate = EntrySignalGate(
            min_probability=settings.paper_probabilistic_entry_min_probability,
            min_edge=settings.paper_probabilistic_entry_min_net_edge,
            max_weather_age_seconds=settings.paper_weather_max_age_seconds,
        )
        self._intraday_model = IntradayMaximumNoModel()
        self.orders: _VersionedOrders = _VersionedOrders()
        self._reserved_for_orders_cache: tuple[int, Decimal] | None = None
        self._entered_markets_today_cache: tuple[tuple[int], set[str]] | None = None
        self._daily_entry_count_cache: tuple[tuple[int, date], int] | None = None
        self._daily_value_entry_count_cache: tuple[tuple[int, date], int] | None = None
        self._last_preemption_at: datetime | None = None
        self._orders_pruned_at: datetime | None = None
        self.positions: dict[str, PaperPosition] = {}
        self.closed_trades: list[PaperClosedTrade] = []
        self._daily_pnl_cache: tuple[
            tuple[date, str, tuple[PaperClosedTrade, ...]], Decimal
        ] | None = None
        self.signals: list[PaperSignal] = []
        self.analytics = PaperAnalytics()
        self._recent_buy_trades: dict[str, list[MarketTrade]] = {}
        self._burst_book_history: dict[str, list[_BurstBookObservation]] = {}
        # Paces the forecast-confirmed lane specifically: its source (the
        # ensemble) refreshes every station in one batch, so without this
        # every station it newly qualifies enters in the same instant.
        self._last_probabilistic_entry_at: datetime | None = None
        self._passive_burst_features: dict[str, _PassiveBurstFeatures] = {}
        # First moment a token's *only* fresh confirming source crossed the
        # monotonic threshold, cleared the instant that stops being true --
        # either the reading reverses/goes stale, or a second source shows up
        # and promotes the token to the two_source tier instead. Lets a lone
        # single-source signal wait out
        # paper_first_mover_single_source_confirmation_seconds for
        # independent corroboration before it is allowed to fire alone.
        self._single_source_pending_since: dict[str, datetime] = {}
        # Same idea, mirrored onto the primary/contractual source (the KNYC
        # loss's lane): first moment the primary reading alone -- no fast
        # secondary source in agreement -- crossed the monotonic threshold.
        # Cleared the instant that stops being true, either because the
        # reading reverses or a secondary source corroborates it. Lets a lone
        # primary reading wait out
        # paper_first_mover_primary_confirmation_seconds for that
        # corroboration before it is allowed to fire alone.
        self._primary_pending_since: dict[str, datetime] = {}
        # token_id -> first time the station reading was seen clear of the
        # day's extreme for a forecast-lane candidate; see `_extreme_passed`.
        self._extreme_reversal_since: dict[str, datetime] = {}
        self._passive_analytics_dirty = False
        self._last_passive_checkpoint_at: datetime | None = None
        self.cash = settings.paper_bankroll
        self.realized_pnl = Decimal(0)
        # Raw realized P&L drives bankroll sizing. The baseline lets the
        # operator reset displayed/session metrics without falsifying risk.
        self.metrics_realized_baseline = Decimal(0)
        # Sizing ladder state (see paper_sizing_ladder_*).
        self.sizing_level = 0
        self.sizing_consecutive_wins = 0
        self.high_water_realized_profit = Decimal(0)
        self.wins = 0
        self.losses = 0
        self.fills_today = 0
        self.last_cycle_at: datetime | None = None
        self.last_weather_at: datetime | None = None
        self.last_error: str | None = None

    @staticmethod
    def _is_observation_cross_signal(signal: PaperSignal) -> bool:
        return signal.model_version == EngineState.model_version or signal.first_mover_tier in {
            "contractual",
            "two_source",
            "single_source",
        }

    @staticmethod
    def _id(*parts: str) -> str:
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]
