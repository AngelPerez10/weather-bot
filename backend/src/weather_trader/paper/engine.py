from __future__ import annotations

import hashlib
import logging
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from weather_trader.config import Settings
from weather_trader.domain.models import HKO_STATION_ID, DiscoveredMarket, ResolutionSpec
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.market_data.fees import (
    LEGACY_WEATHER_TAKER_RATE,
    taker_fee_per_share,
    weather_taker_rate_at,
)
from weather_trader.risk.temperature_exposure import TemperatureExposure, worst_temperature_loss
from weather_trader.signals.gate import EntrySignalGate, SignalInput
from weather_trader.signals.intraday_model import IntradayMaximumNoModel
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
    _effective_buffer,
    celsius_to_unit,
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)
from weather_trader.weather import EnsembleExtremeForecast
from weather_trader.weather.metar_settlement import round_half_up

from .analytics import PaperAnalytics
from .models import (
    PaperAccount,
    PaperClosedTrade,
    PaperOrder,
    PaperPosition,
    PaperSignal,
)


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

    def __setitem__(self, key: str, value: "PaperOrder") -> None:
        self.version += 1
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        self.version += 1
        super().__delitem__(key)


logger = logging.getLogger(__name__)


class PaperTradingEngine:
    """Stateful, deterministic paper/shadow portfolio. It cannot submit exchange orders."""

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

    def restore(
        self,
        *,
        cash: Decimal,
        realized_pnl: Decimal,
        metrics_realized_baseline: Decimal = Decimal(0),
        high_water_realized_profit: Decimal,
        wins: int,
        losses: int,
        fills_today: int,
        orders: list[PaperOrder],
        positions: list[PaperPosition],
        closed_trades: list[PaperClosedTrade],
        analytics: dict[str, object] | None = None,
        sizing_level: int = 0,
        sizing_consecutive_wins: int = 0,
    ) -> None:
        self.cash = cash
        self.realized_pnl = realized_pnl
        self.metrics_realized_baseline = metrics_realized_baseline
        self.sizing_level = max(0, min(sizing_level, self._settings.paper_sizing_ladder_max_level))
        self.sizing_consecutive_wins = max(0, sizing_consecutive_wins)
        self.high_water_realized_profit = high_water_realized_profit
        self.wins = wins
        self.losses = losses
        self.fills_today = fills_today
        self.orders = _VersionedOrders((item.order_id, item) for item in orders)
        # dict.__init__ bypasses the overridden __setitem__, so the restored
        # book starts back at version 0 -- the same version an empty book has.
        # Anything cached against the previous book would look current.
        self._reserved_for_orders_cache = None
        self._entered_markets_today_cache = None
        self._daily_entry_count_cache = None
        self._daily_value_entry_count_cache = None
        self._last_preemption_at = None
        self._orders_pruned_at = None
        # Positions are addressed by market throughout the engine. Restoring
        # them by position_id made an open position impossible to update or
        # close normally after a service restart.
        self.positions = {item.market_id: item for item in positions}
        self.closed_trades = closed_trades
        self.analytics.restore(analytics)
        analytics_has_history = bool(
            isinstance(analytics, dict) and (analytics.get("calibration") or analytics.get("exits"))
        )
        analytics_has_horizon_history = bool(
            isinstance(analytics, dict) and analytics.get("horizon_trial_ids")
        )
        if not analytics_has_history:
            # Backfill the execution model from the bounded trade history when
            # restoring an older checkpoint that predates analytics snapshots.
            for trade in closed_trades:
                self.analytics.observe_exit(
                    trial_id=trade.trade_id,
                    city=trade.city,
                    station_id=trade.station_id,
                    entry_price=trade.entry_average,
                    exit_price=trade.exit_price,
                    hold_seconds=trade.hold_seconds,
                )
                if trade.reason in {
                    "market_resolution_win",
                    "market_resolution_loss",
                }:
                    self.analytics.observe_resolution(
                        probability=trade.model_probability,
                        city=trade.city,
                        station_id=trade.station_id,
                        success=trade.reason == "market_resolution_win",
                    )
        elif not analytics_has_horizon_history:
            for trade in closed_trades:
                self.analytics.observe_exit_horizons(
                    trial_id=trade.trade_id,
                    city=trade.city,
                    station_id=trade.station_id,
                    entry_price=trade.entry_average,
                    exit_price=trade.exit_price,
                    hold_seconds=trade.hold_seconds,
                )

    def cycle(
        self,
        candidates: list[PaperCandidate],
        now: datetime | None = None,
        trades: list[MarketTrade] | None = None,
        *,
        allow_new_entries: bool = True,
        evaluate_entries: bool = True,
        entry_candidates: list[PaperCandidate] | None = None,
        entry_block_reason: str = "market_stream_disconnected",
    ) -> tuple[bool, tuple[PaperSignal, ...]]:
        decision_time = now or datetime.now(UTC)
        # Only on the periodic full cycle, never on the much more frequent
        # per-book-update `market_update` -- rate-limited internally too
        # (see `_prune_terminal_orders`), so this adds no per-cycle cost of
        # its own once the backlog it was measured against is cleared.
        self._prune_terminal_orders(decision_time)
        books = {item.token_id: item.book for item in candidates}
        candidates_by_token = {item.token_id: item for item in candidates}
        market_trades = trades or []
        self._record_market_trades(market_trades, decision_time)
        before = self._portfolio_fingerprint()
        analytics_changed = self._observe_quick_exit_timeouts(decision_time)
        self._passive_analytics_dirty = (
            self._observe_passive_candidates(candidates, decision_time)
            or self._passive_analytics_dirty
        )
        analytics_changed = self._passive_checkpoint_due(decision_time) or analytics_changed
        signal_start = len(self.signals)
        self._arm_exit_orders(books, decision_time)
        self._process_resting_exits(books, decision_time, market_trades)
        self._mark_and_exit(books, decision_time, candidates_by_token)
        if allow_new_entries:
            self._process_orders(
                books,
                decision_time,
                market_trades,
                candidates_by_token=candidates_by_token,
            )
            new_order_ids = (
                self._evaluate_entries(
                    entry_candidates if entry_candidates is not None else candidates,
                    decision_time,
                )
                if evaluate_entries
                else set()
            )
        else:
            self._cancel_open_entry_orders(entry_block_reason)
            new_order_ids = set()
        self._process_new_orders_and_exit(
            books, decision_time, new_order_ids, candidates_by_token
        )
        new_signals = tuple(self.signals[signal_start:])
        self._finish_cycle(decision_time)
        return analytics_changed or self._portfolio_fingerprint() != before, new_signals

    def _cancel_open_entry_orders(self, reason: str) -> None:
        """Fail closed on buys while preserving independent exit management."""

        for order_id, order in list(self.orders.items()):
            if (
                order.status in {"OPEN", "PARTIAL"}
                and order.side == "BUY"
                and order.purpose == "ENTRY"
            ):
                self.orders[order_id] = order.model_copy(
                    update={"status": "CANCELLED", "cancel_reason": reason}
                )

    def market_update(
        self,
        candidates: list[PaperCandidate],
        books: dict[str, LocalOrderBook],
        now: datetime | None = None,
        trades: list[MarketTrade] | None = None,
        *,
        allow_new_entries: bool = True,
        entry_block_reason: str = "operator_paused",
    ) -> tuple[bool, tuple[PaperSignal, ...]]:
        """React to one WebSocket update without waiting for the REST cycle.

        `allow_new_entries=False` stops opening while every exit path below
        keeps running, which is what an operator pause has to mean: walking
        away from open positions is more dangerous than holding them.
        """

        decision_time = now or datetime.now(UTC)
        candidates_by_token = {item.token_id: item for item in candidates}
        before = self._portfolio_fingerprint()
        analytics_changed = self._observe_quick_exit_timeouts(decision_time)
        signal_start = len(self.signals)
        market_trades = trades or []
        self._record_market_trades(market_trades, decision_time)
        self._passive_analytics_dirty = (
            self._observe_passive_candidates(candidates, decision_time)
            or self._passive_analytics_dirty
        )
        analytics_changed = self._passive_checkpoint_due(decision_time) or analytics_changed
        self._arm_exit_orders(books, decision_time)
        self._process_resting_exits(books, decision_time, market_trades)
        self._mark_and_exit(books, decision_time, candidates_by_token)
        if allow_new_entries:
            self._process_orders(
                books,
                decision_time,
                market_trades,
                cancel_missing_books=False,
                candidates_by_token=candidates_by_token,
            )
            new_order_ids = self._evaluate_entries(candidates, decision_time)
        else:
            self._cancel_open_entry_orders(entry_block_reason)
            new_order_ids = set()
        self._process_new_orders_and_exit(
            books, decision_time, new_order_ids, candidates_by_token
        )
        new_signals = tuple(self.signals[signal_start:])
        self._finish_cycle(decision_time)
        return analytics_changed or self._portfolio_fingerprint() != before, new_signals

    def _observe_quick_exit_timeouts(self, now: datetime) -> bool:
        changed = False
        for position in self.positions.values():
            elapsed = Decimal(str(max(0.0, (now - position.opened_at).total_seconds())))
            changed = (
                self.analytics.observe_quick_timeout(
                    trial_id=position.position_id,
                    city=position.city,
                    station_id=position.station_id,
                    entry_price=position.average_entry,
                    elapsed_seconds=elapsed,
                )
                or changed
            )
            changed = (
                self.analytics.observe_horizon_timeouts(
                    trial_id=position.position_id,
                    city=position.city,
                    station_id=position.station_id,
                    entry_price=position.average_entry,
                    elapsed_seconds=elapsed,
                )
                or changed
            )
        return changed

    def _record_market_trades(self, trades: list[MarketTrade], now: datetime) -> None:
        cutoff = now - timedelta(seconds=self._settings.paper_rapid_exit_flow_window_seconds)
        for trade in trades:
            if trade.side == "BUY":
                self._recent_buy_trades.setdefault(trade.token_id, []).append(trade)
        for token_id, history in list(self._recent_buy_trades.items()):
            retained = [trade for trade in history if trade.traded_at >= cutoff]
            if retained:
                self._recent_buy_trades[token_id] = retained[-1000:]
            else:
                self._recent_buy_trades.pop(token_id, None)

    def _recent_buy_flow(self, token_id: str, minimum_price: Decimal, now: datetime) -> Decimal:
        cutoff = now - timedelta(seconds=self._settings.paper_rapid_exit_flow_window_seconds)
        return sum(
            (
                trade.size
                for trade in self._recent_buy_trades.get(token_id, ())
                if trade.traded_at >= cutoff and trade.price >= minimum_price
            ),
            Decimal(0),
        )

    def _buy_flow_between(
        self,
        token_id: str,
        start: datetime,
        end: datetime,
        *,
        minimum_price: Decimal | None = None,
    ) -> Decimal:
        return sum(
            (
                trade.size
                for trade in self._recent_buy_trades.get(token_id, ())
                if start <= trade.traded_at < end
                and (minimum_price is None or trade.price >= minimum_price)
            ),
            Decimal(0),
        )

    @staticmethod
    def _observation_at_or_before(
        history: list[_BurstBookObservation], cutoff: datetime
    ) -> _BurstBookObservation | None:
        """The most recent entry timed at or before ``cutoff``, or ``None``.

        ``history`` is appended in time order, so this is the same entry a
        reverse scan for the first ``observed_at <= cutoff`` would find --
        just located by a bisect instead of walking the list, which matters
        here because this runs per tracked token on every book update.
        """

        index = bisect_right(history, cutoff, key=lambda item: item.observed_at)
        return history[index - 1] if index else None

    def _observe_passive_candidates(
        self, candidates: list[PaperCandidate], now: datetime
    ) -> bool:
        """Learn time-to-99 from public books without opening paper positions."""

        changed = False
        history_seconds = self._settings.paper_passive_burst_history_seconds
        flow_seconds = self._settings.paper_passive_burst_flow_seconds
        cutoff = now - timedelta(seconds=history_seconds)
        recent_start = now - timedelta(seconds=flow_seconds)
        # This runs on every book update and walks every tracked token, so a
        # linear rescan here cost more than the rest of the reactor combined.
        # The history is appended in time order, which makes expiry a prefix
        # drop: locate the boundary and reslice only when something actually
        # falls out. The retained items are identical either way.
        for token_id, history in list(self._burst_book_history.items()):
            expired = bisect_left(history, cutoff, key=lambda item: item.observed_at)
            if expired >= len(history):
                self._burst_book_history.pop(token_id, None)
                continue
            start = max(expired, len(history) - 200)
            if start:
                self._burst_book_history[token_id] = history[start:]

        moving_tokens_by_event: dict[str, set[str]] = {}
        for token_id, history in self._burst_book_history.items():
            if not history:
                continue
            latest = history[-1]
            earlier = self._observation_at_or_before(history, recent_start)
            if earlier is None:
                continue
            bid_up = (
                latest.best_bid is not None
                and earlier.best_bid is not None
                and latest.best_bid - earlier.best_bid >= Decimal("0.01")
            )
            ask_up = (
                latest.best_ask is not None
                and earlier.best_ask is not None
                and latest.best_ask - earlier.best_ask >= Decimal("0.01")
            )
            if bid_up or ask_up:
                moving_tokens_by_event.setdefault(latest.event_id, set()).add(token_id)

        for candidate in candidates:
            history = self._burst_book_history.get(candidate.token_id, [])
            earlier = self._observation_at_or_before(history, recent_start)
            if earlier is None:
                continue
            current_bid = candidate.book.best_bid
            current_ask = candidate.book.best_ask
            bid_up = (
                current_bid is not None
                and earlier.best_bid is not None
                and current_bid - earlier.best_bid >= Decimal("0.01")
            )
            ask_up = (
                current_ask is not None
                and earlier.best_ask is not None
                and current_ask - earlier.best_ask >= Decimal("0.01")
            )
            if bid_up or ask_up:
                moving_tokens_by_event.setdefault(
                    candidate.market.event_id, set()
                ).add(candidate.token_id)

        for candidate in candidates:
            book = candidate.book
            ask = book.best_ask
            bid = book.best_bid
            if not book.synchronized or ask is None or bid is None:
                continue
            history = self._burst_book_history.get(candidate.token_id, [])
            prior_asks = [
                item.best_ask
                for item in history
                if item.best_ask is not None and item.observed_at >= cutoff
            ]
            ask_discount = max(
                Decimal(0),
                (max(prior_asks) - ask) if prior_asks else Decimal(0),
            )
            previous_start = now - timedelta(seconds=flow_seconds * 2)
            recent_flow = self._buy_flow_between(
                candidate.token_id,
                recent_start,
                now + timedelta(microseconds=1),
                minimum_price=self._settings.paper_exit_final,
            )
            previous_flow = self._buy_flow_between(
                candidate.token_id,
                previous_start,
                recent_start,
                minimum_price=self._settings.paper_exit_final,
            )
            buy_acceleration = max(Decimal(0), recent_flow - previous_flow)

            current_queue = book.ask_depth_at_price(self._settings.paper_exit_final)
            queue_reference = next(
                (
                    item
                    for item in reversed(history)
                    if item.observed_at <= recent_start
                ),
                None,
            )
            queue_reduction = max(
                Decimal(0),
                (
                    queue_reference.exit_queue - current_queue
                    if queue_reference is not None
                    else Decimal(0)
                ),
            )

            sibling_moves = len(
                moving_tokens_by_event.get(candidate.market.event_id, set())
                - {candidate.token_id}
            )

            observation_at = candidate.extrema.latest_observed_at
            observation_recent = bool(
                observation_at is not None
                and 0
                <= (now - observation_at).total_seconds()
                <= self._settings.paper_passive_burst_observation_seconds
            )
            forecast_recent = bool(
                candidate.forecast is not None
                and 0
                <= (now - candidate.forecast.generated_at).total_seconds()
                <= self._settings.paper_passive_burst_ensemble_seconds
            )
            weather_recent = observation_recent or forecast_recent
            ask_temporarily_cheap = (
                ask_discount >= self._settings.paper_passive_burst_min_ask_discount
            )
            buying_accelerated = (
                buy_acceleration
                >= self._settings.paper_passive_burst_min_buy_acceleration
            )
            queue_reducing = (
                queue_reduction
                >= self._settings.paper_passive_burst_min_queue_reduction
            )
            siblings_moving = (
                sibling_moves >= self._settings.paper_passive_burst_min_sibling_moves
            )
            context_key = (
                f"w{int(weather_recent)}-d{int(ask_temporarily_cheap)}-"
                f"b{int(buying_accelerated)}-q{int(queue_reducing)}-"
                f"s{int(siblings_moving)}"
            )
            features = _PassiveBurstFeatures(
                context_key=context_key,
                weather_recent=weather_recent,
                ask_discount=ask_discount,
                buy_acceleration=buy_acceleration,
                exit_queue_reduction=queue_reduction,
                sibling_moves=sibling_moves,
            )
            self._passive_burst_features[candidate.token_id] = features
            microstructure_feature_count = sum(
                int(value)
                for value in (
                    ask_temporarily_cheap,
                    buying_accelerated,
                    queue_reducing,
                    siblings_moving,
                )
            )
            actionable_snapshot = False
            burst_structure_ready = bool(
                weather_recent
                and book.spread is not None
                and book.spread <= self._settings.paper_fast_exit_max_spread
                and microstructure_feature_count
                >= self._settings.paper_passive_burst_min_feature_count
            )
            # Ensemble projection loops over every member. Run it only for the
            # small subset whose live book already resembles a burst, keeping
            # the three-second safety sweep cheap across ~1,800 tokens.
            if burst_structure_ready:
                forecast_probability_yes = self._forecast_probability_yes(candidate)
                forecast_probability = (
                    (
                        Decimal(1) - forecast_probability_yes
                        if candidate.outcome == "No"
                        else forecast_probability_yes
                    )
                    if forecast_probability_yes is not None
                    else Decimal(0)
                )
                authoritative = (
                    candidate.primary_extrema
                    if self._settings.paper_require_primary_source_confirmation
                    else candidate.extrema
                )
                monotonic_candidate = False
                if authoritative is not None:
                    impossible = yes_is_monotonically_impossible(
                        candidate.represented,
                        observed_maximum_celsius=authoritative.maximum_celsius,
                        observed_minimum_celsius=authoritative.minimum_celsius,
                        correction_buffer=self._settings.paper_monotonic_correction_buffer,
                    )
                    certain = yes_is_monotonically_certain(
                        candidate.represented,
                        observed_maximum_celsius=authoritative.maximum_celsius,
                        observed_minimum_celsius=authoritative.minimum_celsius,
                        correction_buffer=self._settings.paper_monotonic_correction_buffer,
                    )
                    monotonic_candidate = (
                        impossible if candidate.outcome == "No" else certain
                    )
                actionable_snapshot = bool(
                    monotonic_candidate
                    or forecast_probability
                    >= self._settings.paper_fast_exit_min_probability
                )
            changed = self.analytics.observe_passive_candidate(
                token_id=candidate.token_id,
                city=candidate.spec.city or "Unknown",
                station_id=candidate.spec.station_id or candidate.extrema.station_id,
                entry_price=ask,
                exit_bid_depth=book.bid_depth_at_or_above(
                    self._settings.paper_exit_final
                ),
                minimum_exit_shares=candidate.min_order_size,
                observed_at=now,
                context_key=context_key,
                max_contexts_per_token=(
                    self._settings.paper_passive_burst_max_contexts_per_token
                ),
                start_new_trial=actionable_snapshot,
            ) or changed
            history.append(
                _BurstBookObservation(
                    observed_at=now,
                    event_id=candidate.market.event_id,
                    best_bid=bid,
                    best_ask=ask,
                    exit_queue=current_queue,
                )
            )
            self._burst_book_history[candidate.token_id] = history[-200:]
        return changed

    def _passive_checkpoint_due(self, now: datetime) -> bool:
        if not self._passive_analytics_dirty:
            return False
        if (
            self._last_passive_checkpoint_at is not None
            and (now - self._last_passive_checkpoint_at).total_seconds()
            < self._settings.paper_passive_burst_checkpoint_seconds
        ):
            return False
        self._last_passive_checkpoint_at = now
        self._passive_analytics_dirty = False
        return True

    def _evaluate_entries(
        self, candidates: list[PaperCandidate], decision_time: datetime
    ) -> set[str]:
        if not self._settings.paper_engine_entries_enabled:
            # 2026-09-15: every legacy lane is retired in favour of the
            # distribution lane (paper/distribution.py); signals are still
            # evaluated for telemetry, but nothing is bought here.
            return set()
        # Keep two sets with different semantics. A market traded earlier
        # today must not be re-entered, but it must stop counting toward the
        # concurrent-open-market cap once its position/order is closed. The
        # previous implementation mixed both concepts and silently stopped
        # after six lifetime entries for the day.
        active_markets = {item.market_id for item in self.positions.values()} | {
            item.market_id for item in self.orders.values() if item.status in {"OPEN", "PARTIAL"}
        }
        existing_markets = active_markets | self._entered_markets_today(decision_time)
        daily_entries = self._daily_entry_count(decision_time)
        daily_value_entries = self._daily_value_entry_count(decision_time)
        new_order_ids: set[str] = set()
        anomaly_ceiling = self._settings.paper_anomaly_entry_ceiling
        anomaly_open_markets = sum(
            1 for position in self.positions.values() if position.average_entry < anomaly_ceiling
        ) + sum(
            1
            for order in self.orders.values()
            if order.status in {"OPEN", "PARTIAL"} and order.limit_price < anomaly_ceiling
        )
        value_open_markets = sum(
            1
            for position in self.positions.values()
            if anomaly_ceiling <= position.average_entry < self._settings.paper_fast_entry_floor
        ) + sum(
            1
            for order in self.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
            and anomaly_ceiling <= order.limit_price < self._settings.paper_fast_entry_floor
        )
        ranked: list[tuple[Decimal, str, PaperCandidate, PaperSignal]] = []
        for candidate in candidates:
            if self._settings.paper_current_date_only:
                market_timezone = ZoneInfo(
                    candidate.spec.timezone or self._settings.paper_trading_timezone
                )
                local_today = decision_time.astimezone(market_timezone).date()
                target_date = candidate.spec.local_date or candidate.extrema.local_date
                if target_date != local_today:
                    self.signals.append(
                        self._signal(
                            candidate,
                            decision_time,
                            forced_reasons=("target_date_not_today",),
                        )
                    )
                    continue
            signal = self._signal(candidate, decision_time)
            self.signals.append(signal)
            if signal.allowed and candidate.market.market_id not in existing_markets:
                # The reference wallet's median buy is near 0.96. Ranking only
                # by edge systematically preferred cheap contracts, so favor
                # executable prices near that observed center while preserving
                # a small edge tie-breaker.
                distance = abs(signal.ask_price - self._settings.paper_reference_target_entry)
                if signal.ask_price < anomaly_ceiling:
                    lane = "anomaly"
                elif self._is_observation_cross_signal(signal):
                    # An official observation has made this outcome
                    # irreversible. These are the reference-style stale-quote
                    # captures and must not be blocked by the small quota used
                    # for speculative ensemble-only value entries.
                    lane = "monotonic"
                elif signal.ask_price < self._settings.paper_fast_entry_floor:
                    lane = "value"
                else:
                    lane = "fast"
                # Do not give 97–98¢ contracts or already-prefilled exits a
                # special rank. Confidence, edge and similarity to the
                # reference price distribution decide across all lanes.
                lane_bonus = Decimal("0.25") if lane == "monotonic" else Decimal(0)
                rapid_horizon_score = (
                    signal.quick_exit_probability_5s * Decimal("0.12")
                    + signal.quick_exit_probability_15s * Decimal("0.08")
                    + signal.quick_exit_probability_60s * Decimal("0.04")
                    + signal.quick_exit_probability_300s * Decimal("0.01")
                )
                live_burst_score = Decimal("0.04") * Decimal(
                    sum(
                        int(value)
                        for value in (
                            signal.burst_ask_discount
                            >= self._settings.paper_passive_burst_min_ask_discount,
                            signal.burst_buy_acceleration
                            >= self._settings.paper_passive_burst_min_buy_acceleration,
                            signal.burst_exit_queue_reduction
                            >= self._settings.paper_passive_burst_min_queue_reduction,
                            signal.burst_sibling_moves
                            >= self._settings.paper_passive_burst_min_sibling_moves,
                        )
                    )
                )
                # Liquidity is not evenly spread: the busiest 10% of markets
                # carry roughly two-thirds of all 24h volume, and this is what
                # predicts whether the 0.99 exit fills in seconds or sits
                # waiting for resolution -- capital tied up 55 minutes in a
                # dead market is capital that cannot take the next signal.
                # Capped so one enormous market cannot swamp every other term;
                # $1,000 is already deep into the liquid end of this universe.
                volume_score = (
                    min(candidate.market.volume_24hr or Decimal(0), Decimal(1000))
                    / Decimal(1000)
                    * Decimal("0.15")
                )
                reference_score = (
                    Decimal(1)
                    - distance
                    + signal.net_edge * Decimal("0.05")
                    + rapid_horizon_score
                    + live_burst_score
                    - min(signal.quick_exit_expected_seconds, Decimal("900")) / Decimal("9000")
                    + signal.local_time_priority
                    + lane_bonus
                    + volume_score
                    + (Decimal("0.20") if signal.first_mover_observation else Decimal(0))
                )
                ranked.append((reference_score, lane, candidate, signal))
        for reference_score, lane, candidate, signal in sorted(
            ranked, key=lambda item: item[0], reverse=True
        ):
            max_open_markets = self._settings.paper_max_open_markets
            if max_open_markets > 0 and len(active_markets) >= max_open_markets:
                break
            if (
                self._settings.paper_daily_entry_limit > 0
                and daily_entries >= self._settings.paper_daily_entry_limit
            ):
                break
            if self._available_to_deploy() < Decimal(1):
                # Out of cash for this one -- before giving up on it, check
                # whether a weaker resting order deserves to lose its spot to
                # this demonstrably better signal instead. See
                # `_preempt_for_better_signal` for what "weaker" and
                # "demonstrably" mean; it does nothing (and this still
                # breaks) unless a real, safe candidate exists to cancel.
                if self._settings.paper_capital_preemption_enabled:
                    self._preempt_for_better_signal(reference_score, decision_time)
                if self._available_to_deploy() < Decimal(1):
                    break
            if (
                lane == "value"
                and self._settings.paper_max_value_open_markets > 0
                and value_open_markets >= self._settings.paper_max_value_open_markets
            ):
                continue
            if (
                lane == "value"
                and self._settings.paper_daily_value_entry_limit > 0
                and daily_value_entries >= self._settings.paper_daily_value_entry_limit
            ):
                continue
            if (
                lane == "anomaly"
                and self._settings.paper_max_anomaly_open_markets > 0
                and anomaly_open_markets >= self._settings.paper_max_anomaly_open_markets
            ):
                continue
            order = self._entry_order(
                candidate, signal, decision_time, reference_score=reference_score
            )
            if order is not None:
                self.orders[order.order_id] = order
                new_order_ids.add(order.order_id)
                existing_markets.add(order.market_id)
                active_markets.add(order.market_id)
                daily_entries += 1
                daily_value_entries += int(lane == "value")
                value_open_markets += int(lane == "value")
                anomaly_open_markets += int(lane == "anomaly")
                if signal.probabilistic_entry:
                    self._last_probabilistic_entry_at = decision_time
        return new_order_ids

    def _process_new_orders_and_exit(
        self,
        books: dict[str, LocalOrderBook],
        decision_time: datetime,
        new_order_ids: set[str],
        candidates_by_token: dict[str, PaperCandidate] | None = None,
    ) -> None:
        # Newly created flash orders may cross real asks immediately. Process
        # them in the same decision tick and then consume a verified 0.99 bid.
        if new_order_ids:
            self._process_orders(
                books,
                decision_time,
                [],
                order_ids=new_order_ids,
                candidates_by_token=candidates_by_token,
            )
        self._arm_exit_orders(books, decision_time)
        self._mark_and_exit(books, decision_time, candidates_by_token)

    def _finish_cycle(self, decision_time: datetime) -> None:
        self.signals = self.signals[-1000:]
        self.last_cycle_at = decision_time
        self.last_error = None

    def _portfolio_fingerprint(self) -> tuple[object, ...]:
        # Only ever compared against another fingerprint taken inside the same
        # call (see cycle/market_update), and dicts preserve insertion order,
        # so the pairs already line up -- sorting them was pure cost. It ran
        # twice per market-reactor event over every order ever created (8,354
        # by 2026-09-06), which the profiler measured as one of the two
        # dominant CPU consumers on a process already pegged at 96% of a core.
        return (
            self.cash,
            self.realized_pnl,
            tuple(
                (order_id, order.status, order.remaining_shares, order.taker_consumed_depth)
                for order_id, order in self.orders.items()
            ),
            tuple(
                (
                    market_id,
                    position.shares,
                    position.cost_basis,
                    position.exit_order_submitted_at,
                    # _process_resting_exits shrinks this on its own, with no
                    # other field moving. Omitting it reports "unchanged", so
                    # the smaller queue is never checkpointed and a restart
                    # reloads a longer queue than really sits ahead of us.
                    position.exit_queue_ahead_shares,
                )
                for market_id, position in self.positions.items()
            ),
            len(self.closed_trades),
        )

    def _monotonic_verdicts(
        self, candidate: PaperCandidate, extrema: StationExtrema
    ) -> tuple[bool, bool]:
        """The (impossible, certain) verdicts for this candidate's "Yes" side."""

        impossible = yes_is_monotonically_impossible(
            candidate.represented,
            observed_maximum_celsius=extrema.maximum_celsius,
            observed_minimum_celsius=extrema.minimum_celsius,
            correction_buffer=self._settings.paper_monotonic_correction_buffer,
            bounded_correction_buffer=self._settings.paper_bounded_monotonic_buffer,
        )
        certain = yes_is_monotonically_certain(
            candidate.represented,
            observed_maximum_celsius=extrema.maximum_celsius,
            observed_minimum_celsius=extrema.minimum_celsius,
            correction_buffer=self._settings.paper_monotonic_correction_buffer,
        )
        return impossible, certain

    def _outcome_is_monotonic_for_extrema(
        self, candidate: PaperCandidate, extrema: StationExtrema
    ) -> bool:
        impossible, certain = self._monotonic_verdicts(candidate, extrema)
        return (candidate.outcome == "No" and impossible) or (
            candidate.outcome == "Yes" and certain
        )

    def _position_data_still_supports_outcome(self, candidate: PaperCandidate) -> bool:
        """Whether the station data behind a monotonic-confirmed entry still
        supports it -- used to exempt monotonic-confirmed positions from the
        price-based stop-loss.

        A thin, illiquid order book moving the mark against us is not
        evidence the trade is wrong, only that few counterparties are quoting
        right now -- exactly what happened to the KLGA NYC position (78.8F
        recorded twice by NOAA, never revised, yet the stop-loss still fired
        on a temporary bid collapse and cost more than the drop itself
        justified). The only thing that should override a monotonic-
        confirmed entry is the station's own reading reversing, not the
        market's mood. Checks both the primary/contractual source and the
        entry's own station extrema, mirroring exactly what the entry
        decision itself was based on.
        """

        primary = candidate.primary_extrema
        if primary is not None and self._outcome_is_monotonic_for_extrema(candidate, primary):
            return True
        return self._outcome_is_monotonic_for_extrema(candidate, candidate.extrema)

    def _position_data_contradicts_outcome(self, candidate: PaperCandidate) -> bool:
        """Whether the station data now makes this position's outcome impossible.

        The mirror image of `_position_data_still_supports_outcome`: that one
        asks "has the reading confirmed we are right", this asks "has it
        confirmed we are wrong". A forecast (non-sealed) position is exited on
        THIS rather than on a price drawdown -- Beijing 2026-09-06 was cut at
        -15.85% by a 12-point price stop while the observed maximum was 31C
        against a 32C strike, i.e. the bet was still live and the market still
        rated it ~75% to win; the price had moved, the weather had not.
        """

        for extrema in (candidate.primary_extrema, candidate.extrema):
            if extrema is None:
                continue
            impossible, certain = self._monotonic_verdicts(candidate, extrema)
            if (candidate.outcome == "No" and certain) or (
                candidate.outcome == "Yes" and impossible
            ):
                return True
        return False

    def _forecast_data_still_supports_outcome(self, candidate: PaperCandidate) -> bool:
        """Whether the *forecast* still backs a probabilistic (non-sealed)
        entry -- the probabilistic-lane equivalent of
        `_position_data_still_supports_outcome`, which only ever returns True
        for a monotonic-confirmed entry and so never shields a probabilistic
        position from the price-based stop-loss.

        Shanghai 2026-09-06 (`4207539`... the 25C minimum-bucket "No") is why:
        entered at 0.80 on the probabilistic lane, the daily low sat at 26C
        the whole time (never contradicting the bet), yet a single thin,
        illiquid book crashed the bid to 0.24 and held it there for the full
        45s confirmation window -- a 52-second round trip to a near-total
        loss on pure order-book noise, not weather. Re-running the same
        ensemble check the entry itself used, on the fresh cycle's forecast,
        answers "does the model that got us in still say so" -- a real signal
        drop below the lane's own confirmation bar still lets the price stop
        count (this is not a blanket exemption), it only bridges a liquidity
        air pocket while the thesis is intact. Falls through to the ordinary
        price-based stop (returns False) whenever no fresh forecast is
        available, so a position is never left unprotected by a missing read.
        """

        probability_yes = self._forecast_probability_yes(candidate)
        if probability_yes is None:
            return False
        probability_for_outcome = (
            probability_yes if candidate.outcome == "Yes" else Decimal(1) - probability_yes
        )
        return probability_for_outcome >= self._settings.paper_probabilistic_entry_min_probability

    def _band_reading_locked_by_reversal(self, candidate: PaperCandidate) -> bool:
        """Whether a two-sided band ("between X-Y") position is, in practice,
        already physically locked in, even though nothing in the shared
        monotonic-verdict machinery can ever say so.

        `yes_is_monotonically_certain` structurally never fires for a band --
        it only recognizes an open-ended threshold (exactly one bound set),
        by design, since a band's own docstring math requires the *other*
        bound to be None. That leaves a "Yes" band entry on the probabilistic
        lane with no physical-certainty signal at all: only the forecast
        bridge (`_forecast_data_still_supports_outcome`), which can lag real
        life. Miami 2026-09-06 (`4209342`, "lowest between 76-77F" Yes) is
        why -- the overnight low locked at 77F for five straight hours, then
        the day warmed straight through the 90s, physically final -- yet the
        price-based stop still fired at -$2.33 because the ensemble forecast
        had not caught up, and nothing else could see the station data was
        already decisive.

        Conservative and stop-loss-only, never used to assert the outcome
        itself (`_position_data_contradicts_outcome` stays fully armed for
        the reverse case): requires a genuine band (both bounds set and
        distinct) and the CURRENT instantaneous reading -- not just the
        running extremum -- already clear of the band by a full buffer, on
        the side away from the extreme being tracked. For a minimum band
        that means now clearly warmer than the band's own top (the cold
        window that could still lower the minimum has passed); for a maximum
        band, now clearly cooler than the band's own bottom.
        """

        represented = candidate.represented
        if (
            represented.lower is None
            or represented.upper is None
            or represented.lower == represented.upper
        ):
            return False
        if candidate.outcome != "Yes":
            return False
        # A 1-2 degree band needs the same wider, band-specific buffer every
        # other two-sided-band certainty check in this codebase uses (the
        # Seattle 2026-09-02 case: ordinary C-to-F conversion/rounding noise
        # on a single reading manufactured a false crossing at the plain
        # 0.5-degree buffer). Reusing only `paper_monotonic_correction_buffer`
        # here would reopen that exact false-certainty failure mode in the
        # opposite direction -- a noisy reading "locking" a band that a real
        # reversal has not actually settled.
        buffer = _effective_buffer(
            represented,
            self._settings.paper_monotonic_correction_buffer,
            self._settings.paper_bounded_monotonic_buffer,
        )
        for extrema in (candidate.primary_extrema, candidate.extrema):
            if extrema is None or extrema.latest_temperature_celsius is None:
                continue
            latest = celsius_to_unit(extrema.latest_temperature_celsius, represented.unit)
            if represented.kind == "minimum":
                running = celsius_to_unit(extrema.minimum_celsius, represented.unit)
                if (
                    represented.lower - buffer <= running <= represented.upper + buffer
                    and latest >= represented.upper + buffer
                ):
                    return True
            else:
                running = celsius_to_unit(extrema.maximum_celsius, represented.unit)
                if (
                    represented.lower - buffer <= running <= represented.upper + buffer
                    and latest <= represented.lower - buffer
                ):
                    return True
        return False

    def _fresh_first_mover_extrema(self, extrema: StationExtrema, now: datetime) -> bool:
        return self._supporting_extrema_within(
            extrema, now, self._settings.paper_first_mover_max_arrival_age_seconds
        )

    def _sealed_supporting_extrema(self, extrema: StationExtrema, now: datetime) -> bool:
        """Whether the report still proves irreversibility, ignoring the race.

        Monotonic impossibility is a claim about physics, not about latency: a
        report showing the day's extreme already passed the strike stays true
        while the observation itself remains the current extreme. Only the
        first-mover tier needs the report to be seconds old.
        """

        return self._supporting_extrema_within(
            extrema,
            now,
            self._settings.paper_monotonic_confirmation_max_arrival_age_seconds,
        )

    def _supporting_extrema_within(
        self, extrema: StationExtrema, now: datetime, max_arrival_age_seconds: int
    ) -> bool:
        observed_at = extrema.latest_observed_at or extrema.latest_received_at
        arrival_age = max(0, int((now - extrema.latest_received_at).total_seconds()))
        observation_lag = max(
            0,
            int((extrema.latest_received_at - observed_at).total_seconds()),
        )
        return bool(
            arrival_age <= max_arrival_age_seconds
            and observation_lag
            <= self._settings.paper_first_mover_max_observation_lag_seconds
        )

    @staticmethod
    def _is_observation_cross_signal(signal: PaperSignal) -> bool:
        return signal.model_version == PaperTradingEngine.model_version or signal.first_mover_tier in {
            "contractual",
            "two_source",
            "single_source",
        }

    def _primary_status(
        self, candidate: PaperCandidate, now: datetime
    ) -> tuple[bool, bool, bool]:
        """Check identity, freshness and disagreement at submission and execution."""
        primary = candidate.primary_extrema
        primary_fetch_age = (
            max(
                0,
                int(
                    (
                        now - (primary.latest_confirmed_at or primary.latest_received_at)
                    ).total_seconds()
                ),
            )
            if primary is not None
            else None
        )
        primary_identity_matches = bool(
            primary is not None
            and primary.station_id.upper() == candidate.extrema.station_id.upper()
            and primary.local_date == candidate.extrema.local_date
        )
        primary_fresh = bool(
            primary_identity_matches
            and primary_fetch_age is not None
            and primary_fetch_age <= self._settings.paper_primary_source_max_fetch_age_seconds
        )
        represented_primary_difference = (
            abs(primary.maximum_celsius - candidate.extrema.maximum_celsius)
            if primary is not None and candidate.represented.kind == "maximum"
            else (
                abs(primary.minimum_celsius - candidate.extrema.minimum_celsius)
                if primary is not None
                else None
            )
        )
        source_disagreement = bool(
            represented_primary_difference is not None
            and represented_primary_difference
            > self._settings.paper_primary_source_max_disagreement_celsius
        )
        return primary_identity_matches, primary_fresh, source_disagreement

    def _contract_matches(self, candidate: PaperCandidate, now: datetime) -> bool:
        spec, primary = candidate.spec, candidate.primary_extrema
        if not self._paper_spec_complete(spec) or primary is None or not spec.timezone:
            return False
        observed = primary.latest_observed_at or primary.latest_received_at
        fresh_at = max(observed, primary.freshness_observed_at or observed)
        return bool(
            not spec.resolution_basis_conflict
            and not spec.ambiguities
            and spec.resolution_source
            and spec.rules_hash == candidate.market.rule_hash
            and candidate.market.accepting_orders
            and not (set(candidate.market.no_trade_reasons) - {"market_restricted"})
            and primary.station_id.upper() == (spec.station_id or "").upper()
            and primary.local_date == spec.local_date == now.astimezone(ZoneInfo(spec.timezone)).date()
            and candidate.represented.unit == spec.unit
            and primary.latest_received_at <= now
            and (primary.latest_confirmed_at or primary.latest_received_at) <= now
            and 0 <= (now - fresh_at).total_seconds() <= self._settings.paper_weather_max_age_seconds
        )

    def _signal(
        self,
        candidate: PaperCandidate,
        now: datetime,
        forced_reasons: tuple[str, ...] = (),
    ) -> PaperSignal:
        fee_rate = candidate.market.taker_fee_rate
        if fee_rate is None:
            fee_rate = weather_taker_rate_at(now)
        primary = candidate.primary_extrema
        primary_identity_matches, primary_fresh, source_disagreement = self._primary_status(
            candidate, now
        )
        primary_ready = primary_fresh and not source_disagreement
        primary_impossible, primary_certain = (
            self._monotonic_verdicts(candidate, primary)
            if primary_ready and primary is not None else (False, False)
        )
        primary_monotonic_confirmation = (
            candidate.outcome == "No" and primary_impossible
        ) or (candidate.outcome == "Yes" and primary_certain)

        confirmation_sources = {
            item.strip()
            for item in self._settings.paper_first_mover_confirmation_sources.split(",")
            if item.strip()
        }
        single_sources = {
            item.strip()
            for item in self._settings.paper_first_mover_single_sources.split(",")
            if item.strip()
        }
        source_extrema = candidate.secondary_extrema or (candidate.extrema,)
        supporting_extrema = tuple(
            extrema
            for extrema in source_extrema
            if (extrema.latest_source or "") in confirmation_sources
            and self._outcome_is_monotonic_for_extrema(candidate, extrema)
        )
        fresh_supporting_extrema = tuple(
            extrema
            for extrema in supporting_extrema
            if self._fresh_first_mover_extrema(extrema, now)
        )
        # The same reports, held only to the irreversibility budget. These never
        # promote the first-mover tier; they only attest that the outcome is
        # already sealed so the monotonic entry style stays available after the
        # 20-second race window has closed.
        sealed_supporting_extrema = tuple(
            extrema
            for extrema in supporting_extrema
            if self._sealed_supporting_extrema(extrema, now)
        )
        secondary_monotonic_confirmation = bool(
            self._settings.paper_first_mover_secondary_enabled
            and any(
                (extrema.latest_source or "") in single_sources
                for extrema in sealed_supporting_extrema
            )
        )
        supporting_sources = tuple(
            sorted({extrema.latest_source or "" for extrema in fresh_supporting_extrema})
        )
        secondary_first_mover_tier: Literal["none", "two_source", "single_source"] = (
            "none"
        )
        if (
            self._settings.paper_first_mover_enabled
            and self._settings.paper_first_mover_secondary_enabled
            and len(supporting_sources) >= 2
        ):
            secondary_first_mover_tier = "two_source"
        elif (
            self._settings.paper_first_mover_enabled
            and self._settings.paper_first_mover_secondary_enabled
            and self._settings.paper_first_mover_single_source_enabled
            and any(source in single_sources for source in supporting_sources)
        ):
            secondary_first_mover_tier = "single_source"
        single_source_awaiting_corroboration = False
        if secondary_first_mover_tier == "single_source":
            confirmation_seconds = (
                self._settings.paper_first_mover_single_source_confirmation_seconds
            )
            pending_since = self._single_source_pending_since.get(candidate.token_id)
            if pending_since is None:
                self._single_source_pending_since[candidate.token_id] = now
                pending_since = now
            elapsed = (now - pending_since).total_seconds()
            if elapsed < confirmation_seconds:
                # A second, independent fast source still has this window to
                # show up and promote the token to two_source. If it doesn't,
                # the single_source tier still fires once the window elapses
                # -- this delays a lone reading, it never blocks it outright.
                single_source_awaiting_corroboration = True
                secondary_first_mover_tier = "none"
        else:
            self._single_source_pending_since.pop(candidate.token_id, None)
        secondary_first_mover = secondary_first_mover_tier != "none"

        # A market that settles on the resolution page's hourly view (or whose
        # rules name two conflicting row sets) can only be sealed by the
        # contractual, hourly-filtered feed. Continuous secondary feeds --
        # synoptic_data, twc_currents_on_demand, the raw METAR cache -- have no
        # notion of "the scheduled hourly report", so a five-minute reading of
        # theirs that clears a band edge says nothing about what the hourly row
        # will show. Seattle 2026-09-02: synoptic + twc sealed "No" on 69.8F
        # while the hourly METAR read 69 and the market resolved YES. Withhold
        # the secondary seal entirely for these markets; primary_monotonic_
        # confirmation (NWS/Wunderground, already hourly-filtered upstream) is
        # unaffected and remains the only way in.
        hourly_only_market = bool(
            candidate.spec.hourly_data_only
            or candidate.spec.resolution_basis_conflict
        )
        hourly_seal_withheld = bool(
            hourly_only_market
            and not primary_monotonic_confirmation
            and (secondary_first_mover or secondary_monotonic_confirmation)
        )
        if hourly_seal_withheld:
            secondary_first_mover = False
            secondary_first_mover_tier = "none"
            secondary_monotonic_confirmation = False

        selected_secondary = (
            max(fresh_supporting_extrema, key=lambda item: item.latest_received_at)
            if secondary_first_mover
            else None
        )

        # Mirror image of the single-source gate above, but for the
        # primary/contractual source: the KNYC loss came from a lone
        # Wunderground/NOAA reading firing an entry the instant it crossed
        # the monotonic threshold, with no independent source in agreement,
        # and the reading was later corrected. Hold it the same way: if no
        # fast secondary source is already backing it up, let it wait for one
        # before it's trusted alone.
        primary_only_monotonic = bool(
            primary_monotonic_confirmation
            and not secondary_first_mover
            and not secondary_monotonic_confirmation
        )
        primary_awaiting_corroboration = False
        if primary_only_monotonic:
            confirmation_seconds = (
                self._settings.paper_first_mover_primary_confirmation_seconds
            )
            primary_pending_since = self._primary_pending_since.get(candidate.token_id)
            if primary_pending_since is None:
                self._primary_pending_since[candidate.token_id] = now
                primary_pending_since = now
            elapsed = (now - primary_pending_since).total_seconds()
            if elapsed < confirmation_seconds:
                # A fast secondary source (noaa_aviation_weather,
                # checkwx_metar, nws_tgftp_metar, synoptic_data) refreshes
                # against the same real-world station every ~15s, so a
                # genuine primary threshold crossing normally has time to
                # pick up that corroboration within this window. If it
                # doesn't, the primary reading still fires alone once the
                # window elapses -- this delays it, it never blocks it
                # outright.
                primary_awaiting_corroboration = True
                primary_monotonic_confirmation = False
        else:
            self._primary_pending_since.pop(candidate.token_id, None)

        source_reasons: list[str] = []
        if self._settings.paper_require_contractual_seal and (
            not primary_monotonic_confirmation or not self._contract_matches(candidate, now)
        ):
            source_reasons.append("contractual_seal_required")
        if hourly_seal_withheld:
            source_reasons.append("hourly_only_market_requires_contractual_seal")
        if single_source_awaiting_corroboration:
            source_reasons.append("first_mover_single_source_awaiting_corroboration")
        if primary_awaiting_corroboration:
            source_reasons.append("first_mover_primary_awaiting_corroboration")
        if self._settings.paper_require_primary_source_confirmation:
            if (primary is None or not primary_identity_matches) and not secondary_first_mover:
                source_reasons.append("primary_source_confirmation_unavailable")
            elif not primary_fresh and not secondary_first_mover:
                source_reasons.append("primary_source_confirmation_stale")
            if source_disagreement and not secondary_first_mover:
                source_reasons.append("primary_secondary_temperature_disagreement")
        quarantined_station_ids = {
            item.strip().upper()
            for item in self._settings.paper_quarantined_station_ids.split(",")
            if item.strip()
        }
        if candidate.extrema.station_id.upper() in quarantined_station_ids:
            source_reasons.append("station_quarantined_pending_calibration")

        authoritative_extrema = (
            primary
            if self._settings.paper_require_primary_source_confirmation
            and primary_ready
            and primary is not None
            else (selected_secondary if selected_secondary is not None else candidate.extrema)
        )
        secondary_impossible = bool(
            secondary_first_mover
            and yes_is_monotonically_impossible(
                candidate.represented,
                observed_maximum_celsius=authoritative_extrema.maximum_celsius,
                observed_minimum_celsius=authoritative_extrema.minimum_celsius,
                correction_buffer=self._settings.paper_monotonic_correction_buffer,
                bounded_correction_buffer=self._settings.paper_bounded_monotonic_buffer,
            )
        )
        secondary_certain = bool(
            secondary_first_mover
            and yes_is_monotonically_certain(
                candidate.represented,
                observed_maximum_celsius=authoritative_extrema.maximum_celsius,
                observed_minimum_celsius=authoritative_extrema.minimum_celsius,
                correction_buffer=self._settings.paper_monotonic_correction_buffer,
            )
        )
        impossible = primary_impossible or secondary_impossible
        certain = primary_certain or secondary_certain
        if not self._settings.paper_require_primary_source_confirmation:
            impossible = yes_is_monotonically_impossible(
            candidate.represented,
            observed_maximum_celsius=authoritative_extrema.maximum_celsius,
            observed_minimum_celsius=authoritative_extrema.minimum_celsius,
            correction_buffer=self._settings.paper_monotonic_correction_buffer,
            bounded_correction_buffer=self._settings.paper_bounded_monotonic_buffer,
            )
            certain = yes_is_monotonically_certain(
                candidate.represented,
                observed_maximum_celsius=authoritative_extrema.maximum_celsius,
                observed_minimum_celsius=authoritative_extrema.minimum_celsius,
                correction_buffer=self._settings.paper_monotonic_correction_buffer,
            )
        local_hour = now.astimezone(ZoneInfo(candidate.spec.timezone or "UTC")).hour
        local_time_priority = self._local_time_priority(candidate, now)
        forecast_probability_yes = self._forecast_probability_yes(candidate)
        probability_no = (
            Decimal("0.999")
            if impossible
            else (
                Decimal("0.001")
                if certain
                else (
                    Decimal(1) - forecast_probability_yes
                    if forecast_probability_yes is not None
                    else min(
                        Decimal("0.995"),
                        self._intraday_model.probability_no(
                            represented=candidate.represented,
                            observed_maximum_celsius=candidate.extrema.maximum_celsius,
                            local_hour=local_hour,
                        ),
                    )
                )
            )
        )
        # Two genuinely independent readings agreeing -- the contractual
        # source plus a fast secondary confirming it, or two fast secondaries
        # agreeing without the contractual source yet -- is stronger evidence
        # than any single reading alone, including the contractual one by
        # itself (which otherwise carries the same flat 0.999 as everything
        # else via `probability_no`). This does not touch a bare primary-only
        # or single-source call; those keep their existing, more conservative
        # ceilings.
        multi_source_corroborated = bool(
            secondary_first_mover_tier == "two_source"
            or (
                primary_monotonic_confirmation
                and (secondary_first_mover or secondary_monotonic_confirmation)
            )
        )
        raw_probability = (
            self._settings.paper_multi_source_corroboration_probability
            if multi_source_corroborated
            else (
                self._settings.paper_first_mover_single_source_probability
                if secondary_first_mover_tier == "single_source"
                else (
                    probability_no
                    if candidate.outcome == "No"
                    else Decimal(1) - probability_no
                )
            )
        )
        station_id = candidate.spec.station_id or candidate.extrema.station_id
        probability, calibration_samples, _ = self.analytics.calibrate(
            raw_probability,
            city=candidate.spec.city or "Unknown",
            station_id=station_id,
        )
        burst_features = self._passive_burst_features.get(
            candidate.token_id, _PassiveBurstFeatures()
        )
        (
            quick_exit_probability,
            historical_exit_seconds,
            quick_exit_sample_count,
        ) = self.analytics.passive_exit_estimate(
            city=candidate.spec.city or "Unknown",
            station_id=station_id,
            entry_price=(candidate.book.best_ask or Decimal("1")),
            context_key=burst_features.context_key,
        )
        quick_exit_horizons = self.analytics.passive_exit_horizon_estimates(
            city=candidate.spec.city or "Unknown",
            station_id=station_id,
            entry_price=(candidate.book.best_ask or Decimal("1")),
            context_key=burst_features.context_key,
        )
        bid = candidate.book.best_bid
        ask = candidate.book.best_ask
        visible_exit_queue = candidate.book.ask_depth_at_price(self._settings.paper_exit_final)
        recent_buy_flow = self._recent_buy_flow(
            candidate.token_id,
            # Only BUYs at the intended exit can consume a resting 0.99 ask.
            # Lower-price prints remain useful burst features, but must not
            # make the projected time-to-exit look artificially short.
            self._settings.paper_exit_final,
            now,
        )
        estimated_entry_shares = max(
            candidate.min_order_size,
            (
                self._max_order_notional() / ask
                if ask is not None and ask > 0
                else candidate.min_order_size
            ),
        )
        projected_exit_seconds = (
            (visible_exit_queue + estimated_entry_shares)
            * Decimal(self._settings.paper_rapid_exit_flow_window_seconds)
            / recent_buy_flow
            if recent_buy_flow > 0
            else Decimal(900)
        )
        quick_exit_expected_seconds = min(
            historical_exit_seconds,
            projected_exit_seconds,
        )
        monotonic_confirmation = primary_monotonic_confirmation or secondary_first_mover or secondary_monotonic_confirmation or (
            not self._settings.paper_require_primary_source_confirmation
            and ((candidate.outcome == "No" and impossible) or (candidate.outcome == "Yes" and certain))
        )
        # True only when nothing but one unconfirmed source is doing the
        # work: no independent second reading backs it up. This is the exact
        # shape of the Houston KHOU case that established the cap in
        # _entry_order -- one source, no corroboration, full-size exposure to
        # whatever that source got wrong. Originally this meant only "the
        # primary contractual source didn't confirm it" (a lone secondary
        # reading). Milan 2026-09-09 (`4321887`, "24C exactly", $20.48 sized
        # on nothing but a fresh-day primary reading) showed the mirror image
        # is exactly as exposed: a monotonic seal asserted by the PRIMARY
        # source alone, in the first hour after local midnight, with no
        # secondary corroboration and no track record yet that day, is
        # uniquely vulnerable to a transient day-boundary artifact in the
        # upstream feed's own "recent window" query -- the position sized to
        # $20.48 (more than double this cap) because a primary-confirmed
        # seal is normally trusted uncapped, which is right once the day is
        # established but not in its first hour with zero corroboration.
        # Never widens the cap to primary-confirmed entries generally --
        # only this narrow, freshly-started-day-with-no-corroboration shape.
        # `local_hour < 2` (not `== 0`): a primary-only seal first appearing
        # at, say, 01:30 local -- a slower feed's first read of the day, or
        # one that simply arrived a bit later -- has exactly as little track
        # record and corroboration as one at 00:05, so capping only the
        # literal top of the hour would have left it reproducing the same
        # >$20 exposure just outside the window anyone tested.
        single_source_monotonic_entry = bool(
            monotonic_confirmation
            and not secondary_first_mover
            and (
                not primary_monotonic_confirmation
                or (local_hour < 2 and not secondary_monotonic_confirmation)
            )
        )
        # Advisory ensemble check -- can only withhold, never grant. If the
        # only thing carrying this entry is one uncorroborated station reading
        # (single-source monotonic, or the single_source first-mover tier) and
        # that reading sits well outside a fresh ensemble's member envelope,
        # treat it as a possible data error and wait for a second independent
        # source. A primary- or two-source-confirmed reading is never touched.
        uncorroborated_single_source = single_source_monotonic_entry or (
            secondary_first_mover and secondary_first_mover_tier == "single_source"
        )
        if uncorroborated_single_source and self._ensemble_reading_is_implausible(
            candidate, authoritative_extrema, now
        ):
            source_reasons.append("ensemble_sanity_veto_uncorroborated_reading")
        min_edge = self._min_edge_for(probability)
        sealed_maker_ceiling = self._sealed_maker_ceiling(probability, min_edge, fee_rate)
        maker_quote = self._maker_limit(
            candidate.book,
            candidate.tick_size,
            self._maker_ceiling(monotonic_confirmation, probability, min_edge, fee_rate),
        )
        anomaly_maker_quote = bool(
            monotonic_confirmation
            and maker_quote is not None
            and self._settings.paper_anomaly_entry_floor
            <= maker_quote
            < self._settings.paper_anomaly_entry_ceiling
            and (ask is None or ask >= self._settings.paper_exit_final)
        )
        # The same shape as the anomaly quote, in the band where the reference
        # trader actually works. Nobody is offering, so there is no ask to take
        # and the only way in is the bid we would post. The upper bound is the
        # dynamic round-trip ceiling, not the flat paper_max_entry_price -- see
        # _sealed_maker_ceiling.
        sealed_maker_quote = bool(
            self._settings.paper_sealed_maker_entry_enabled
            and monotonic_confirmation
            and maker_quote is not None
            and self._settings.paper_anomaly_entry_ceiling
            <= maker_quote
            <= sealed_maker_ceiling
            and (ask is None or ask >= self._settings.paper_exit_final)
        )
        # A bid we would post strictly below the book's best bid rests behind
        # every better bid and only fills once all of them are consumed. When
        # the crowd is already at 0.997-0.999 with thousands queued, that is
        # not a queue position, it is a lottery ticket that reserves capital
        # for nothing (see paper_maker_bid_max_gap_below_best_bid).
        maker_bid_too_far_behind = bool(
            (anomaly_maker_quote or sealed_maker_quote)
            and maker_quote is not None
            and candidate.book.best_bid is not None
            and self._settings.paper_maker_bid_skip_when_behind_best_bid
            and candidate.book.best_bid - maker_quote
            > self._settings.paper_maker_bid_max_gap_below_best_bid
        )
        # A sealed outcome with a real ask at or under the settlement-taker
        # ceiling is a TAKER opportunity (buy ~0.99, settle 1.00), not a
        # resting bid: the behind-best-bid rule must not switch it off.
        settlement_ask_available = bool(
            monotonic_confirmation
            and ask is not None
            and ask <= self._settings.paper_sealed_settlement_max_ask
            and self._settings.paper_sealed_settlement_taker_enabled
        )
        if maker_bid_too_far_behind and not settlement_ask_available:
            anomaly_maker_quote = False
            sealed_maker_quote = False
            source_reasons.append("maker_bid_too_far_behind_best_bid")
        # Once the station has irreversibly crossed the contract boundary, a
        # small resting maker bid can wait for a temporary CLOB dislocation.
        # Ensemble-only forecasts are always evaluated at the executable ask.
        reference_price = (
            maker_quote
            if (anomaly_maker_quote or sealed_maker_quote) and maker_quote is not None
            else (ask if ask is not None else Decimal(1))
        )
        # A price this low on the side we would buy means the market is ~90%+
        # sure our seal is wrong. A contractual, hourly-filtered seal may still
        # be genuinely first and enter that cheap; a seal resting only on
        # continuous secondary feeds may not -- it has to wait for the
        # contractual source to agree (Seattle 2026-09-02: a two-source
        # synoptic/twc seal bought "No" at 0.04 against a market that was right).
        monotonic_market_divergence = bool(
            self._settings.paper_monotonic_min_market_agreement_price > 0
            and monotonic_confirmation
            and not primary_monotonic_confirmation
            and reference_price
            < self._settings.paper_monotonic_min_market_agreement_price
        )
        if monotonic_market_divergence:
            source_reasons.append("monotonic_entry_contradicts_market_consensus")
        weather_timestamp = (
            authoritative_extrema.latest_observed_at or authoritative_extrema.latest_received_at
        )
        weather_age = max(
            0,
            int(
                (
                    now
                    - max(
                        weather_timestamp,
                        authoritative_extrema.freshness_observed_at or weather_timestamp,
                    )
                ).total_seconds()
            ),
        )
        provider_delay_seconds = (
            max(
                0,
                int(
                    (
                        authoritative_extrema.latest_provider_received_at - weather_timestamp
                    ).total_seconds()
                ),
            )
            if authoritative_extrema.latest_provider_received_at is not None
            else None
        )
        provider_at = authoritative_extrema.latest_provider_received_at
        detection_delay_seconds = (
            int((authoritative_extrema.latest_received_at - provider_at).total_seconds())
            if provider_at is not None and weather_timestamp <= provider_at <= authoritative_extrema.latest_received_at
            else None
        )
        arrival_age_seconds = max(
            0,
            int((now - authoritative_extrema.latest_received_at).total_seconds()),
        )
        observation_lag_seconds = max(
            0,
            int((authoritative_extrema.latest_received_at - weather_timestamp).total_seconds()),
        )
        first_mover_observation = bool(
            self._settings.paper_first_mover_enabled
            and monotonic_confirmation
            and arrival_age_seconds <= self._settings.paper_first_mover_max_arrival_age_seconds
            and observation_lag_seconds
            <= self._settings.paper_first_mover_max_observation_lag_seconds
        )
        first_mover_observation = first_mover_observation or secondary_first_mover
        first_mover_tier: Literal[
            "none", "contractual", "two_source", "single_source"
        ] = (
            secondary_first_mover_tier
            if secondary_first_mover
            else ("contractual" if first_mover_observation else "none")
        )
        confirming_sources = (
            supporting_sources
            if secondary_first_mover
            else (
                (authoritative_extrema.latest_source or "",)
                if first_mover_tier == "contractual"
                else ()
            )
        )
        spread = candidate.book.spread
        bid_depth = candidate.book.cumulative_depth("BUY", 5)
        final_exit_depth = candidate.book.bid_depth_at_or_above(self._settings.paper_exit_final)
        entry_book_fresh = self._fresh_entry_book_timestamp(candidate.book, now) is not None
        gate = (
            self._high_confidence_gate
            if probability >= self._settings.paper_high_confidence_min_probability
            else self._gate
        )
        station_matches = bool(
            candidate.spec.station_id
            and candidate.spec.station_id.upper() == candidate.extrema.station_id.upper()
        )
        # The probabilistic (forecast-confidence) lane is held toward
        # resolution rather than flipped fast, so it tolerates a wider spread
        # than a fast-flip entry -- the reference trader's real overnight fills
        # sit on 3-5c books. This is only a loose precondition to widen the
        # spread input; the real lane gate (probabilistic_entry_ready) is
        # enforced downstream, so a candidate that widens the tolerance here
        # but is not actually a probabilistic entry is still rejected there.
        probabilistic_spread_candidate = bool(
            self._settings.paper_probabilistic_entry_enabled
            and not monotonic_confirmation
            and candidate.forecast is not None
            and not candidate.forecast.bias_capped
            and ask is not None
            and ask >= self._settings.paper_probabilistic_entry_min_ask_price
        )
        effective_max_spread = (
            max(
                self._settings.paper_max_entry_spread,
                self._settings.paper_probabilistic_entry_max_spread,
            )
            if probabilistic_spread_candidate
            else self._settings.paper_max_entry_spread
        )
        signal_input = SignalInput(
            model_probability=probability,
            # Entry selection is evaluated at executable liquidity.
            ask_price=reference_price,
            fees=taker_fee_per_share(reference_price, fee_rate),
            expected_slippage=Decimal(0),
            adverse_selection_penalty=self._SIGNAL_ADVERSE_SELECTION_PENALTY,
            data_uncertainty_penalty=self._SIGNAL_DATA_UNCERTAINTY_PENALTY,
            weather_data_age_seconds=weather_age,
            resolution_confidence=(
                Decimal("0.98")
                if self._paper_spec_complete(candidate.spec)
                and station_matches
                and (
                    not self._settings.paper_require_primary_source_confirmation
                    or primary_ready
                    or secondary_first_mover
                )
                else Decimal(0)
            ),
            exit_liquidity_satisfied=bid_depth >= candidate.min_order_size,
            maximum_spread_satisfied=(
                spread is not None and spread <= effective_max_spread
            )
            or anomaly_maker_quote
            or sealed_maker_quote
            or (ask is None and bid is not None),
            daily_loss_limit_reached=self._daily_realized_pnl(now)
            <= -(self._settings.paper_bankroll * self._settings.paper_daily_loss_fraction),
            market_loss_limit_reached=False,
            station_disagreement=source_disagreement and not secondary_first_mover,
            rules_unchanged="rules_changed" not in candidate.market.no_trade_reasons,
            orderbook_synchronized=candidate.book.synchronized and entry_book_fresh,
        )
        decision = gate.evaluate(signal_input)
        # Same signal, evaluated against the looser probabilistic thresholds.
        # Unused unless `probabilistic_entry_ready` below actually waives the
        # general gate with it -- computing it here (once, off the shared
        # `signal_input`) avoids duplicating the net-edge/expected-value math.
        probabilistic_decision = self._probabilistic_gate.evaluate(signal_input)
        forced_reasons = (*forced_reasons, *source_reasons)
        reasons = [*forced_reasons, *decision.reasons]
        if not station_matches:
            reasons.append("market_station_mismatch")
        if not entry_book_fresh:
            reasons.append("entry_book_stale")
        forecast_age = (
            max(0, int((now - candidate.forecast.generated_at).total_seconds()))
            if candidate.forecast is not None
            else self._settings.paper_forecast_max_age_seconds + 1
        )
        minimum_local_hour = (
            self._settings.paper_forecast_min_local_hour_maximum
            if candidate.represented.kind == "maximum"
            else self._settings.paper_forecast_min_local_hour_minimum
        )
        forecast_window_open = local_hour >= minimum_local_hour
        forecast_quality_ok = bool(
            candidate.forecast is not None
            and forecast_probability_yes is not None
            and forecast_window_open
            and candidate.forecast.member_count >= self._settings.paper_forecast_min_members
            and candidate.forecast.model_count >= self._settings.paper_forecast_min_models
            and forecast_age <= self._settings.paper_forecast_max_age_seconds
        )
        # Near-total confidence, for every lane except the probabilistic one.
        forecast_confirmation = bool(
            forecast_quality_ok and probability >= self._settings.paper_forecast_min_probability
        )
        # A real but lower bar (moderate default: 80%), for the probabilistic
        # lane only -- the whole point of that lane is to act before the
        # market has priced in what forecast_confirmation would require.
        probabilistic_min_probability = self._settings.paper_probabilistic_entry_min_probability
        if candidate.forecast is not None and candidate.forecast.source == "nbm":
            # NBM is a fallback whose pseudo-members are not yet calibrated
            # against our own resolutions (2026-11-23): its own, stricter floor.
            probabilistic_min_probability = max(
                probabilistic_min_probability,
                self._settings.paper_nbm_entry_min_probability,
            )
        probabilistic_forecast_confirmation = bool(
            forecast_quality_ok and probability >= probabilistic_min_probability
        )
        if candidate.forecast is not None and candidate.forecast.bias_capped:
            reasons.append("ensemble_bias_capped")
        # An exact-equality bucket ("exactly N degrees") is not the same risk
        # as a threshold/band: a band only needs the day headed the right
        # direction, but an exact bucket needs the extreme to land on one
        # specific number, and the moderate 80% forecast bar cannot tell
        # "close but still moving" from "will land exactly here." Seoul,
        # Beijing, Qingdao (x2), Moscow, London and Munich (2026-09-07) all
        # lost this exact way the day this lane's capital was raised. Gated
        # separately from the general forecast window above, on its own
        # (later) local-hour floor.
        exact_bucket = bool(
            candidate.represented.lower is not None
            and candidate.represented.upper is not None
            and candidate.represented.lower == candidate.represented.upper
        )
        exact_bucket_window_open = bool(
            not exact_bucket
            or local_hour
            >= (
                self._settings.paper_probabilistic_entry_exact_bucket_min_local_hour_maximum
                if candidate.represented.kind == "maximum"
                else self._settings.paper_probabilistic_entry_exact_bucket_min_local_hour_minimum
            )
        )
        if exact_bucket and not exact_bucket_window_open:
            reasons.append("exact_bucket_extreme_window_not_open")
        # Folded into the same flag so every forecast path that honours the
        # exact-bucket clock also honours this; a sealed entry never needs it.
        if (
            exact_bucket
            and candidate.outcome == "Yes"
            and not self._settings.paper_probabilistic_exact_bucket_yes_enabled
            and not monotonic_confirmation
        ):
            reasons.append("exact_bucket_yes_disabled")
            exact_bucket_window_open = False
        recent_history_contradiction = bool(
            not monotonic_confirmation
            and self._recent_history_contradicts_no(candidate)
        )
        if recent_history_contradiction:
            reasons.append("recent_history_contradicts_forecast")
        # Fail closed (2026-11-23 review): with the history missing -- right
        # after a restart, or a station the archive did not return -- the
        # veto used to pass every No silently.
        if not monotonic_confirmation and self._recent_history_unavailable(candidate):
            reasons.append("recent_history_unavailable")
            recent_history_contradiction = True
        forecast_off_track = bool(
            not monotonic_confirmation and self._ensemble_off_track(candidate)
        )
        if forecast_off_track:
            reasons.append("ensemble_off_track_vs_observations")
        forecast_center_too_close = bool(
            not monotonic_confirmation and self._forecast_center_too_close(candidate)
        )
        if forecast_center_too_close:
            reasons.append("forecast_center_too_close_to_bin")
            forecast_off_track = True
        # Folded into the same flag the probabilistic lane checks below, so
        # the physical test cannot be waived by any path that honours the
        # clock one. Applies to every forecast-only entry, not just exact
        # buckets -- see paper_probabilistic_extreme_reversal_degrees.
        if (
            self._settings.paper_probabilistic_extreme_reversal_enabled
            and not monotonic_confirmation
            and not self._extreme_passed(candidate, now)
        ):
            reasons.append("extreme_not_yet_passed")
            exact_bucket_window_open = False
        # The reference trader keeps trading through this exact monotonic
        # requirement: their real fills run 93-99c on a forecast that has not
        # physically sealed yet, not only on already-recorded extremes. This
        # narrow, opt-in lane lets a *small* position through on that same
        # shape -- unanimous fresh ensemble, ask >= 0.70 (the reference
        # trader's own real floor; below it the market is disagreeing with
        # the model, not just discounting it) -- without reopening the full
        # forecast-only lane closed on 2026-08-31. Sized separately and far
        # smaller in _entry_order (paper_probabilistic_entry_max_order_notional)
        # precisely because it is not a physical fact yet. Confirmation uses
        # the lane's own, lower probability bar (`probabilistic_forecast_
        # confirmation`) -- the strict 99.5% bar would defeat the point, since
        # by then the market has usually already repriced.
        probabilistic_entry_ready = bool(
            self._settings.paper_probabilistic_entry_enabled
            and probabilistic_forecast_confirmation
            and candidate.forecast is not None
            and not candidate.forecast.bias_capped
            and not monotonic_confirmation
            and ask is not None
            and ask >= self._settings.paper_probabilistic_entry_min_ask_price
            and exact_bucket_window_open
            and not recent_history_contradiction
            and not forecast_off_track
        )
        confirmation_satisfied = monotonic_confirmation or probabilistic_entry_ready or (
            not self._settings.paper_require_monotonic_confirmation
            and self._settings.paper_allow_ensemble_confirmation
            and forecast_confirmation
            # `exact_bucket_window_open` is a no-op (True) for anything that
            # isn't a genuine exact-equality bucket -- wired in here too so
            # this fallback path (only reachable when
            # paper_require_monotonic_confirmation=False, a real, supported
            # config other tests toggle) can't admit an exact-equality-bucket
            # trade a full hour before the floor the 2026-09-07 Seoul/
            # Beijing/Qingdao/Moscow/London/Munich postmortem added -- it was
            # previously wired only into `probabilistic_entry_ready`.
            and exact_bucket_window_open
            and not recent_history_contradiction
            and not forecast_off_track
        )
        # Forecast-only entries remain eligible across the complete valid CLOB
        # price domain when the ensemble is fresh, unanimous enough and the
        # executable quote has positive net value. Price is never a substitute
        # for confidence, freshness, liquidity or edge after fees.
        value_entry = reference_price < self._settings.paper_reference_target_entry
        value_confirmation_satisfied = (
            not value_entry
            or monotonic_confirmation
            or (
                probabilistic_forecast_confirmation
                and probabilistic_decision.expected_value > 0
            )
        )
        if not value_confirmation_satisfied:
            reasons.append("value_entry_requires_monotonic_confirmation")
        style_floor = (
            min(
                self._settings.paper_monotonic_entry_floor,
                self._settings.paper_anomaly_entry_floor,
            )
            if monotonic_confirmation
            else (
                self._settings.paper_ensemble_entry_floor
                if forecast_confirmation
                else self._settings.paper_reference_entry_floor
            )
        )
        if reference_price < style_floor:
            reasons.append("entry_price_below_reference_style_floor")
        if not monotonic_confirmation:
            reasons.append("intraday_probability_not_monotonic_confirmation")
            if self._settings.paper_require_monotonic_confirmation:
                reasons.append("monotonic_confirmation_required")
            if candidate.forecast is None:
                if self._settings.paper_forecast_ensemble_enabled:
                    reasons.append("ensemble_forecast_unavailable")
            elif not forecast_window_open:
                reasons.append("ensemble_local_entry_window_not_open")
            elif candidate.forecast.member_count < self._settings.paper_forecast_min_members:
                reasons.append("ensemble_members_insufficient")
            elif candidate.forecast.model_count < self._settings.paper_forecast_min_models:
                reasons.append("ensemble_models_insufficient")
            elif forecast_age > self._settings.paper_forecast_max_age_seconds:
                reasons.append("ensemble_forecast_stale")
            elif probability < self._settings.paper_forecast_min_probability:
                reasons.append("ensemble_probability_below_threshold")
            if not confirmation_satisfied:
                reasons.append("high_confidence_confirmation_required")
        strict_price_entry = reference_price > Decimal("0.98")
        fast_exit_ready = final_exit_depth >= candidate.min_order_size
        round_trip_net = (
            self._settings.paper_exit_final
            - taker_fee_per_share(self._settings.paper_exit_final, fee_rate)
            - reference_price
            - taker_fee_per_share(reference_price, fee_rate)
        )
        # A sealed-maker quote is priced (via `_sealed_maker_ceiling`) against
        # true settlement, not a forced 0.99 flip -- `reprice_and_exit` holds
        # it to real settlement at 1.00 unless a 0.99 buyer shows up first.
        # Judging it here by the flip-based round_trip_net would reject a
        # price the ceiling itself just approved, the instant that price rose
        # above 0.99 (settlement has no taker fee: `_exit_fee_per_share(1)`
        # is 0 by construction).
        round_trip_net_vs_settlement = (
            Decimal(1)
            - reference_price
            - taker_fee_per_share(reference_price, fee_rate)
        )
        # Hold-to-resolution: the daily extreme is sealed, so the outcome is a
        # physical fact. A thin/wide book is only an exit-speed risk here -- the
        # position is held (the stop-loss disables itself while the station
        # reading still supports the outcome) and settles at 1.00. Waive the
        # book-speed gates, but only when it is cheap enough to still profit if
        # flipped at 0.99 and the book is fresh and synchronized. Size is capped
        # separately so a thin book can absorb the fill.
        #
        # This lane commits capital until settlement with no fast way out, so
        # for a market that settles on the hourly view (or whose rules name two
        # conflicting row sets) it demands the contractual, hourly-filtered seal
        # rather than a secondary-feed one: a wrong secondary seal here is not
        # an exit-speed problem, it is a held loss to settlement.
        hold_to_resolution_entry = bool(
            self._settings.paper_hold_to_resolution_enabled
            and monotonic_confirmation
            and (primary_monotonic_confirmation or not hourly_only_market)
            and reference_price <= self._settings.paper_hold_to_resolution_max_ask
            and round_trip_net >= self._settings.paper_hold_to_resolution_min_net_edge
            and decision.expected_value > 0
            and candidate.book.synchronized
            and entry_book_fresh
        )
        # A low ask and a 0.99 bid cannot coexist in a valid same-token book.
        # Requiring the 0.99 buyer before every entry therefore eliminated the
        # reference-style irreversible lane. Exempt only direct irreversible
        # fills at 98¢ or less; forecast-only and >98¢ entries retain the gate.
        irreversible_flash_entry = bool(
            monotonic_confirmation
            and self._settings.paper_monotonic_flash_entry
            and reference_price <= Decimal("0.98")
        )
        # The reference trader holds thin, wide overnight books for up to an
        # hour on this same forecast-confidence shape rather than demanding a
        # fast 0.99 flip. The probabilistic lane is opt-in, ask-floored,
        # separately size-capped and cooldown-limited, and a wrong forecast is
        # still caught by the active price stop-loss and the hold-to-resolution
        # time cap. Waive the book-*speed* gates for it exactly as for a sealed
        # hold -- but never the data-integrity gates (source disagreement,
        # stale/desynced book, station match, resolution confidence), which
        # stay in forced_reasons / the decision inputs.
        probabilistic_book_waiver = bool(
            probabilistic_entry_ready
            and self._settings.paper_probabilistic_entry_waive_book_gates
        )
        prefilled_exit_required = bool(
            self._settings.paper_require_fast_exit_liquidity
            and not irreversible_flash_entry
            and not hold_to_resolution_entry
            and not probabilistic_book_waiver
        )
        if prefilled_exit_required and not fast_exit_ready:
            reasons.append("fast_exit_liquidity_insufficient")
        strict_price_criteria = True
        # Above 98c the base gate only demands expected value > 0, which reduces
        # to probability > ask: a razor-thin test with no room for model error,
        # while a wrong-side settlement costs ~99c against a ~1c win. Keep an
        # explicit confidence floor as that missing margin.
        if strict_price_entry and probability < self._settings.paper_strict_price_min_probability:
            reasons.append("strict_price_requires_probability_0.999")
            strict_price_criteria = False
        if strict_price_entry and (
            round_trip_net_vs_settlement if sealed_maker_quote else round_trip_net
        ) <= 0:
            reasons.append("entry_has_no_net_round_trip_profit")
            strict_price_criteria = False
        # A strict 0.99 exit is only useful for live-like short holds when the
        # entry itself has a credible, auditable path to that price. We cannot
        # know the future order flow, so use observable proxies instead of
        # pretending a buyer already exists: fresh book, tight spread,
        # executable entry depth, positive edge and either an irreversible
        # station threshold or an uncapped high-agreement ensemble.
        fast_entry_depth = candidate.book.ask_depth_between(
            style_floor, self._settings.paper_max_entry_price
        )
        fast_forecast_confirmation = bool(
            forecast_confirmation
            and candidate.forecast is not None
            and not candidate.forecast.bias_capped
        )
        fast_path_confirmation = monotonic_confirmation or fast_forecast_confirmation
        fast_path_ready = bool(
            fast_path_confirmation
            and probability >= self._settings.paper_fast_exit_min_probability
            and decision.net_edge >= self._settings.paper_fast_exit_min_net_edge
            and ask is not None
            and ask <= self._settings.paper_fast_exit_max_ask
            and spread is not None
            and spread <= self._settings.paper_fast_exit_max_spread
            and weather_age <= self._settings.paper_fast_exit_max_weather_age_seconds
            and candidate.book.synchronized
            and entry_book_fresh
            and fast_entry_depth >= candidate.min_order_size
        )
        if (
            self._settings.paper_require_fast_exit_path
            and not fast_path_ready
            and not hold_to_resolution_entry
            and not probabilistic_book_waiver
        ):
            reasons.append("fast_exit_path_not_ready")
        rapid_confirmation = bool(
            monotonic_confirmation
            or (
                fast_forecast_confirmation
                and probability >= self._settings.paper_fast_exit_min_probability
            )
        )
        rapid_exit_structural_ready = bool(
            rapid_confirmation
            and ask is not None
            and bid is not None
            and ask >= self._settings.paper_rapid_exit_min_entry_ask
            and ask <= self._settings.paper_max_entry_price
            and bid >= self._settings.paper_rapid_exit_min_best_bid
            and spread is not None
            and spread <= self._settings.paper_fast_exit_max_spread
            and visible_exit_queue <= self._settings.paper_rapid_exit_max_visible_queue_shares
            and candidate.book.synchronized
            and entry_book_fresh
        )
        passive_sample_count = min(
            quick_exit_horizons[5][1], quick_exit_horizons[15][1]
        )
        passive_feature_count = sum(
            int(value)
            for value in (
                burst_features.ask_discount
                >= self._settings.paper_passive_burst_min_ask_discount,
                burst_features.buy_acceleration
                >= self._settings.paper_passive_burst_min_buy_acceleration,
                burst_features.exit_queue_reduction
                >= self._settings.paper_passive_burst_min_queue_reduction,
                burst_features.sibling_moves
                >= self._settings.paper_passive_burst_min_sibling_moves,
            )
        )
        learned_passive_burst_ready = bool(
            probability >= self._settings.paper_fast_exit_min_probability
            and burst_features.weather_recent
            and spread is not None
            and spread <= self._settings.paper_fast_exit_max_spread
            and passive_feature_count
            >= self._settings.paper_passive_burst_min_feature_count
            and passive_sample_count
            >= self._settings.paper_passive_burst_min_samples
            and quick_exit_horizons[5][0]
            >= self._settings.paper_passive_burst_min_probability_5s
            and quick_exit_horizons[15][0]
            >= self._settings.paper_passive_burst_min_probability_15s
        )
        # A fresh irreversible report may itself create the demand burst.
        # Waiting for existing follower flow guarantees arriving late. Normal
        # confidence, edge, synchronized-book, spread, structural-liquidity,
        # exposure and bankroll gates still remain in force.
        passive_burst_ready = first_mover_observation or learned_passive_burst_ready
        confirmed_exit_flow_ready = bool(
            recent_buy_flow > 0
            and projected_exit_seconds
            <= Decimal(self._settings.paper_rapid_exit_max_projected_seconds)
            and burst_features.buy_acceleration
            >= self._settings.paper_passive_burst_min_buy_acceleration
            and burst_features.exit_queue_reduction
            >= self._settings.paper_passive_burst_min_queue_reduction
        )
        # A thin 0.99 ask queue is useful ranking information, but it does not
        # predict that a buyer will arrive. Forecast-only candidates need an
        # observed 0.99 demand burst or a calibrated passive model; only an
        # irreversible weather report may anticipate that flow.
        #
        # Requiring flow that is already visible cannot be met at the only
        # moment worth entering: the 0.99 bid wall forms *after* the report is
        # priced in, so a gate waiting for it rejects every correct entry and
        # then never learns otherwise. A sealed outcome is the evidence that the
        # wall is coming; if it is slow, the position still resolves in our
        # favour, so the cost is locked capital rather than a loss.
        # Opt-in, and only for a candidate the forecast gate has already
        # confirmed at its own probability floor (paper_forecast_min_probability).
        # This is not the sealed case above: the forecast can still be the rare
        # miss, so sizing carries a separate cap (see _entry_order) rather than
        # the full per-order budget.
        # The Madrid/Houston failures were not "bought before sealing" --
        # they were buying while the market screamed disagreement (asks of
        # 0.31 and 0.14 against a 0.997 model claim). The reference trader's
        # own real range for this style of entry bottoms out around 0.70-0.77
        # (a $1,050 Denver buy at 0.77 that closed at 0.99 is the concrete
        # case that set this floor); below that, a gap this wide between the
        # market and the model is evidence the model is the one that is
        # wrong, not a bigger discount to capture.
        # Computed once, above, alongside confirmation_satisfied -- reused
        # here rather than recomputed so the two can never drift apart.
        probabilistic_flow_bypass = probabilistic_entry_ready
        projected_flow_ready = bool(
            first_mover_observation
            or monotonic_confirmation
            or confirmed_exit_flow_ready
            or learned_passive_burst_ready
            or probabilistic_flow_bypass
        )
        rapid_exit_book_ready = rapid_exit_structural_ready and projected_flow_ready
        if self._settings.paper_require_passive_burst and not passive_burst_ready:
            reasons.append("passive_burst_not_ready")
            if passive_sample_count < self._settings.paper_passive_burst_min_samples:
                reasons.append("passive_burst_samples_insufficient")
            if not burst_features.weather_recent:
                reasons.append("passive_burst_weather_change_missing")
            if (
                burst_features.ask_discount
                < self._settings.paper_passive_burst_min_ask_discount
            ):
                reasons.append("passive_burst_ask_not_temporarily_cheap")
            if (
                burst_features.buy_acceleration
                < self._settings.paper_passive_burst_min_buy_acceleration
            ):
                reasons.append("passive_burst_buy_flow_not_accelerating")
            if (
                burst_features.exit_queue_reduction
                < self._settings.paper_passive_burst_min_queue_reduction
            ):
                reasons.append("passive_burst_exit_queue_not_reducing")
            if (
                burst_features.sibling_moves
                < self._settings.paper_passive_burst_min_sibling_moves
            ):
                reasons.append("passive_burst_sibling_markets_not_moving")
            if (
                quick_exit_horizons[5][0]
                < self._settings.paper_passive_burst_min_probability_5s
                or quick_exit_horizons[15][0]
                < self._settings.paper_passive_burst_min_probability_15s
            ):
                reasons.append("passive_burst_probability_below_threshold")
        rapid_exit_gate_ready = rapid_exit_book_ready
        burst_gate_satisfied = (
            passive_burst_ready or not self._settings.paper_require_passive_burst
        )
        rapid_exit_tier: Literal[
            "not_ready", "bootstrap", "confirmed", "first_mover"
        ] = (
            "first_mover"
            if rapid_exit_book_ready and burst_gate_satisfied and first_mover_observation
            else (
                "confirmed"
                if rapid_exit_book_ready and burst_gate_satisfied
                else "not_ready"
            )
        )
        # Every other gate this signal must also clear. When any of these is
        # already failing, the rapid-exit book is not the reason the signal is
        # held -- and 2026-09-10 measurement found that is true for essentially
        # every blocked signal (0 of 2728 were held by the rapid-exit gate
        # alone). Emitting the rapid-exit reasons anyway just buried the real
        # blocker under 5 lines of noise in `/porque` / the diagnostic panel.
        # So the rapid-exit reasons are reported only when the rapid-exit gate
        # is genuinely the deciding one. `signal_allowed` below is unchanged --
        # this only trims what gets shown, never what admits a trade.
        # A forecast-only entry must clear the probabilistic lane's OWN gate
        # (its minimum net edge). It used to pass on the general gate alone,
        # which at p >= 0.94 asks only 0.5-2.5c, so the lane's configured
        # edge never bound and forecast bets were bought at 0.975-0.985 for
        # ~1c of upside against the whole stake (2026-11-23 review).
        forecast_only_entry = bool(probabilistic_entry_ready and not monotonic_confirmation)
        if forecast_only_entry and not probabilistic_decision.allowed:
            reasons.extend(
                f"probabilistic_{reason}"
                for reason in probabilistic_decision.reasons
                if f"probabilistic_{reason}" not in reasons
            )
        entry_gate_allowed = (
            probabilistic_decision.allowed
            if forecast_only_entry
            else decision.allowed
            or (probabilistic_entry_ready and probabilistic_decision.allowed)
        )
        admissible_except_rapid_exit = bool(
            entry_gate_allowed
            and not forced_reasons
            and reference_price >= style_floor
            and station_matches
            and confirmation_satisfied
            and value_confirmation_satisfied
            and (not prefilled_exit_required or fast_exit_ready)
            and strict_price_criteria
            and (
                not self._settings.paper_require_fast_exit_path
                or fast_path_ready
                or hold_to_resolution_entry
                or probabilistic_book_waiver
            )
            and (
                not self._settings.paper_require_passive_burst
                or passive_burst_ready
            )
        )
        if (
            self._settings.paper_require_rapid_exit_book
            and not rapid_exit_gate_ready
            and not hold_to_resolution_entry
            and not probabilistic_book_waiver
            # Same waiver, same reason as hold_to_resolution: the structural
            # checks below read an ask that does not exist here, and a sealed
            # outcome makes a thin book exit-speed risk rather than a wrong
            # call. Bounded by paper_sealed_maker_max_order_notional.
            and not sealed_maker_quote
            and admissible_except_rapid_exit
        ):
            reasons.append("rapid_exit_book_not_ready")
            if not projected_flow_ready:
                reasons.append("rapid_exit_flow_too_slow")
                if (
                    visible_exit_queue
                    <= self._settings.paper_rapid_exit_thin_queue_shares
                    and recent_buy_flow == 0
                ):
                    reasons.append("thin_exit_queue_without_real_buy_flow")
            if not rapid_exit_structural_ready:
                # "Structurally not ready" spans nine independent book
                # conditions, so the aggregate reason alone cannot say which one
                # rejected a signal that already cleared the weather gates.
                # Naming the failing condition is what separates a book that is
                # merely stale from one whose spread is too wide to qualify.
                reasons.extend(
                    f"rapid_exit_structural_{name}"
                    for name, satisfied in (
                        ("confirmation_missing", rapid_confirmation),
                        ("no_ask", ask is not None),
                        ("no_bid", bid is not None),
                        (
                            "ask_below_floor",
                            ask is None
                            or ask >= self._settings.paper_rapid_exit_min_entry_ask,
                        ),
                        (
                            "ask_above_max_entry",
                            ask is None or ask <= self._settings.paper_max_entry_price,
                        ),
                        (
                            "bid_below_floor",
                            bid is None
                            or bid >= self._settings.paper_rapid_exit_min_best_bid,
                        ),
                        (
                            "spread_too_wide",
                            spread is not None
                            and spread <= self._settings.paper_fast_exit_max_spread,
                        ),
                        (
                            "exit_queue_too_deep",
                            visible_exit_queue
                            <= self._settings.paper_rapid_exit_max_visible_queue_shares,
                        ),
                        ("book_desynchronized", candidate.book.synchronized),
                        ("book_stale", entry_book_fresh),
                    )
                    if not satisfied
                )
        signal_id = self._id(candidate.market.market_id, candidate.token_id, now.isoformat())
        observed = (
            celsius_to_unit(authoritative_extrema.maximum_celsius, candidate.represented.unit)
            if candidate.represented.kind == "maximum"
            else celsius_to_unit(authoritative_extrema.minimum_celsius, candidate.represented.unit)
        )
        signal_allowed = bool(
            admissible_except_rapid_exit
            and (
                not self._settings.paper_require_rapid_exit_book
                or rapid_exit_gate_ready
                or hold_to_resolution_entry
                or probabilistic_book_waiver
                # Must mirror the waiver on the `reasons` block above. When
                # the two disagree the signal comes back refused with an
                # EMPTY reasons list, which is the least diagnosable state
                # the engine can produce -- `/porque` has nothing to show.
                or sealed_maker_quote
            )
        )
        # 2026-09-09: Denver (4324364, "80-81F" No) and Austin (4325361,
        # "100-101F" No) both entered at 11:55-12:21 local -- well before
        # paper_forecast_min_local_hour_maximum (14:00 local), which every
        # non-monotonic "highest temperature" entry is supposed to clear.
        # Exhaustive static review (settings dump on the live process,
        # timezone verified against resolution_specs in Postgres, every
        # admission path traced) could not find how confirmation_satisfied
        # was satisfied without either monotonic_confirmation (physically
        # false -- the station reading was nowhere near the band at entry)
        # or forecast_window_open (false at that hour). Logs the exact gate
        # state the next time this shape recurs instead of trying to
        # reconstruct it after the fact again.
        if (
            signal_allowed
            and not monotonic_confirmation
            and not forecast_window_open
            and candidate.represented.lower is not None
            and candidate.represented.upper is not None
        ):
            logger.warning(
                "Entry authorized before the local-hour floor opened: "
                "market=%s city=%s kind=%s lower=%s upper=%s local_hour=%s "
                "minimum_local_hour=%s monotonic_confirmation=%s "
                "probabilistic_entry_ready=%s forecast_confirmation=%s "
                "confirmation_satisfied=%s decision_allowed=%s "
                "forecast_present=%s forecast_probability_yes=%s "
                "probability=%s model_version=%s",
                candidate.market.market_id,
                candidate.spec.city,
                candidate.represented.kind,
                candidate.represented.lower,
                candidate.represented.upper,
                local_hour,
                minimum_local_hour,
                monotonic_confirmation,
                probabilistic_entry_ready,
                forecast_confirmation,
                confirmation_satisfied,
                decision.allowed,
                candidate.forecast is not None,
                forecast_probability_yes,
                probability,
                self.model_version if monotonic_confirmation else self._intraday_model.version,
            )
        return PaperSignal(
            signal_id=signal_id,
            market_id=candidate.market.market_id,
            token_id=candidate.token_id,
            title=candidate.market.question,
            city=candidate.spec.city or "Unknown",
            target_date=candidate.spec.local_date or candidate.extrema.local_date,
            outcome=candidate.outcome,
            generated_at=now,
            tz=candidate.spec.timezone,
            market_mid_probability=(bid + ask) / 2 if bid is not None and ask is not None else None,
            taker_fee_rate=fee_rate,
            model_probability=probability,
            ask_price=reference_price,
            fair_price=decision.fair_price,
            net_edge=decision.net_edge,
            expected_value=decision.expected_value,
            weather_age_seconds=weather_age,
            observed_extreme=observed,
            observed_unit=candidate.represented.unit,
            model_version=(
                "secondary-observation-cross-v1"
                if secondary_first_mover_tier == "two_source"
                else (
                    "single-secondary-observation-cross-v1"
                    if secondary_first_mover_tier == "single_source"
                    else (
                        self.model_version
                        if monotonic_confirmation
                        else (
                            candidate.forecast.model_version
                            if forecast_confirmation and candidate.forecast is not None
                            else self._intraday_model.version
                        )
                    )
                )
            ),
            allowed=signal_allowed,
            reasons=tuple(sorted(set(reasons))),
            station_id=station_id,
            raw_model_probability=raw_probability,
            calibration_samples=calibration_samples,
            quick_exit_probability=quick_exit_probability,
            quick_exit_expected_seconds=quick_exit_expected_seconds,
            quick_exit_sample_count=quick_exit_sample_count,
            quick_exit_probability_5s=quick_exit_horizons[5][0],
            quick_exit_probability_15s=quick_exit_horizons[15][0],
            quick_exit_probability_60s=quick_exit_horizons[60][0],
            quick_exit_probability_300s=quick_exit_horizons[300][0],
            rapid_exit_tier=rapid_exit_tier,
            passive_burst_context=burst_features.context_key,
            passive_burst_samples=passive_sample_count,
            passive_burst_ready=passive_burst_ready,
            burst_ask_discount=burst_features.ask_discount,
            burst_buy_acceleration=burst_features.buy_acceleration,
            burst_exit_queue_reduction=burst_features.exit_queue_reduction,
            burst_sibling_moves=burst_features.sibling_moves,
            recent_buy_flow_shares=recent_buy_flow,
            visible_exit_queue_shares=visible_exit_queue,
            projected_exit_seconds=projected_exit_seconds,
            provider_delay_seconds=provider_delay_seconds,
            detection_delay_seconds=detection_delay_seconds,
            weather_observed_at=authoritative_extrema.latest_observed_at,
            observation_to_receive_seconds=observation_lag_seconds,
            decision_after_receive_seconds=arrival_age_seconds,
            local_time_priority=local_time_priority,
            first_mover_observation=first_mover_observation,
            observation_source=authoritative_extrema.latest_source or "",
            first_mover_tier=first_mover_tier,
            confirming_sources=confirming_sources,
            primary_source_disagreement=source_disagreement,
            probabilistic_entry=probabilistic_flow_bypass,
            single_source_monotonic_entry=single_source_monotonic_entry,
            hold_to_resolution_entry=hold_to_resolution_entry,
            sealed_maker_entry=sealed_maker_quote,
        )

    @staticmethod
    def _local_time_priority(candidate: PaperCandidate, decision_time: datetime) -> Decimal:
        """Prefer the reference wallet's city-local information windows.

        Analysis of 1,038 reference BUYs in maximum-temperature markets placed
        80.7% between 11:00 and 16:59 local time, with the highest density from
        13:00 to 15:59. Minimum-temperature BUYs centered near 05:00. This is a
        ranking bonus only: exceptional high-confidence signals remain eligible
        outside the window, and no additional weather request is made.
        """

        local = decision_time.astimezone(ZoneInfo(candidate.spec.timezone or "UTC"))
        hour = Decimal(local.hour) + Decimal(local.minute) / Decimal(60)
        if candidate.represented.kind == "maximum":
            if Decimal(13) <= hour < Decimal(16):
                return Decimal("0.16")
            if Decimal(11) <= hour < Decimal(18):
                return Decimal("0.10")
            return Decimal(0)
        if Decimal(3) <= hour < Decimal(7):
            return Decimal("0.16")
        if Decimal(0) <= hour < Decimal(9):
            return Decimal("0.08")
        return Decimal(0)

    def _ensemble_reading_is_implausible(
        self,
        candidate: PaperCandidate,
        extrema: StationExtrema,
        now: datetime,
    ) -> bool:
        """True when a fresh ensemble finds this candidate's own outcome
        unlikely, so a lone reading asserting it is a possible data error.

        Advisory only. Callers use it to *withhold* an uncorroborated
        single-source confirmation until a second source agrees -- it never
        grants a confirmation, and a stale or thin ensemble simply returns
        False so an Open-Meteo outage cannot block trading. The check is on
        the outcome the reading seals, not on the observed-so-far extreme,
        so a maximum that has not peaked yet is never mistaken for an error.
        """

        if not self._settings.paper_forecast_sanity_veto_enabled:
            return False
        forecast = candidate.forecast
        if forecast is None or forecast.local_date != extrema.local_date:
            return False
        forecast_age = (now - forecast.generated_at).total_seconds()
        if forecast_age > self._settings.paper_forecast_max_age_seconds:
            return False
        members = (
            forecast.member_maxima_celsius
            if candidate.represented.kind == "maximum"
            else forecast.member_minima_celsius
        )
        if len(members) < self._settings.paper_forecast_sanity_veto_min_members:
            return False
        probability_yes = self._forecast_probability_yes(candidate)
        if probability_yes is None:
            return False
        ensemble_probability_for_outcome = (
            probability_yes
            if candidate.outcome == "Yes"
            else Decimal(1) - probability_yes
        )
        return (
            ensemble_probability_for_outcome
            < self._settings.paper_forecast_sanity_veto_min_outcome_probability
        )

    def _forecast_center_too_close(self, candidate: PaperCandidate) -> bool:
        """Whether the ensemble's own median extreme sits within
        `paper_probabilistic_min_forecast_center_distance_degrees` of the bin a
        No bet needs the extreme to miss (or inside it). See the setting."""

        limit = self._settings.paper_probabilistic_min_forecast_center_distance_degrees
        forecast = candidate.forecast
        if limit <= 0 or forecast is None or candidate.outcome != "No":
            return False
        represented = candidate.represented
        members = (
            forecast.member_maxima_celsius
            if represented.kind == "maximum"
            else forecast.member_minima_celsius
        )
        if not members:
            return False
        ordered = sorted(members)
        center = celsius_to_unit(ordered[len(ordered) // 2], represented.unit)
        lower, upper = represented.lower, represented.upper
        if lower is not None and upper is not None:
            if lower <= center <= upper:
                return True
            distance = min(abs(center - lower), abs(center - upper))
        elif lower is not None:  # "X or higher": No needs the extreme below X
            distance = lower - center
        elif upper is not None:  # "X or below": No needs the extreme above X
            distance = center - upper
        else:
            return False
        return distance < limit

    def _ensemble_off_track(self, candidate: PaperCandidate) -> bool:
        """Whether today's observations have already proven the ensemble wrong.

        Warsaw 2026-09-13: members put the minimum at 11-13C, the airport was
        reading 7C, and the lane still bought "5C or below" No at 99.7%. A
        member whose forecast extreme the running extreme has already beaten
        cannot be right any more (the real minimum only falls further, the
        real maximum only rises further). When more than
        `paper_probabilistic_max_ensemble_share_already_wrong` of the members
        are in that state, the forecast is not tracking this day and its
        agreement is noise, not evidence. Compared after rounding to the
        market's unit, the same way settlement and `_forecast_probability_yes`
        round.
        """

        forecast = candidate.forecast
        limit = self._settings.paper_probabilistic_max_ensemble_share_already_wrong
        if forecast is None or limit >= 1:
            return False
        represented = candidate.represented
        extrema = candidate.primary_extrema or candidate.extrema
        if represented.kind == "maximum":
            members = forecast.member_maxima_celsius
            observed = celsius_to_unit(extrema.maximum_celsius, represented.unit)
        else:
            members = forecast.member_minima_celsius
            observed = celsius_to_unit(extrema.minimum_celsius, represented.unit)
        if not members:
            return False
        observed = Decimal(round_half_up(observed))
        wrong = 0
        for member in members:
            value = Decimal(round_half_up(celsius_to_unit(member, represented.unit)))
            if (represented.kind == "maximum" and value < observed) or (
                represented.kind == "minimum" and value > observed
            ):
                wrong += 1
        return Decimal(wrong) / Decimal(len(members)) > limit

    def _off_track_threatens_position(self, candidate: PaperCandidate) -> bool:
        """Whether an open forecast position must leave because its forecast
        is off track (`_ensemble_off_track`).

        An off-track day runs past the members in one direction: hotter for a
        maximum, colder for a minimum. Only an outcome that can never be hurt
        by the extreme moving further that way is safe to keep: "X or higher"
        Yes / "X or below" No on a maximum, and "X or below" Yes / "X or
        higher" No on a minimum. Every other shape -- bands, exact buckets and
        the opposite thresholds -- may land in its losing region, and the
        forecast that priced it can no longer say how likely that is
        (Atlanta 2026-11-24).
        """

        if not self._ensemble_off_track(candidate):
            return False
        represented = candidate.represented
        lower, upper = represented.lower, represented.upper
        if represented.kind == "maximum":
            only_helped = (candidate.outcome == "Yes" and upper is None and lower is not None) or (
                candidate.outcome == "No" and lower is None and upper is not None
            )
        else:
            only_helped = (candidate.outcome == "Yes" and lower is None and upper is not None) or (
                candidate.outcome == "No" and upper is None and lower is not None
            )
        return not only_helped

    def _recent_history_contradicts_no(self, candidate: PaperCandidate) -> bool:
        """Whether the station itself, on a recent completed day, produced the
        very extreme this No bet needs not to happen.

        Panama 2026-09-12: "highest 33C or higher" No on a 98% ensemble, with
        34C printed at MPMG four days earlier. A No on a threshold/band/exact
        bucket loses if the extreme lands inside the bin, and the station's
        own last week is direct evidence of what it lands on. Only No bets
        are judged: a Yes on a narrow bin is not refuted by the bin missing
        on other days. Each day's extreme is rounded to the market's unit the
        same way settlement rounds it.
        """

        days = self._settings.paper_probabilistic_recent_history_days
        if days <= 0 or candidate.outcome != "No" or not candidate.recent_daily_extremes:
            return False
        represented = candidate.represented
        for _, maximum_celsius, minimum_celsius in candidate.recent_daily_extremes[:days]:
            extreme = maximum_celsius if represented.kind == "maximum" else minimum_celsius
            value = Decimal(round_half_up(celsius_to_unit(extreme, represented.unit)))
            if (represented.lower is None or value >= represented.lower) and (
                represented.upper is None or value <= represented.upper
            ):
                return True
        return False

    def _recent_history_unavailable(self, candidate: PaperCandidate) -> bool:
        """Whether a No the history veto must judge has too little history.

        One missing day is tolerated (an archive gap); fewer than that and the
        veto cannot vouch for the bet, so it blocks instead of passing.
        """

        days = self._settings.paper_probabilistic_recent_history_days
        if days <= 0 or candidate.outcome != "No":
            return False
        return len(candidate.recent_daily_extremes) < max(1, days - 1)

    def _extreme_passed(self, candidate: PaperCandidate, now: datetime) -> bool:
        """Whether the station says the day's extreme is already behind it.

        A forecast-only entry bets on which bin the extreme *lands* in, so
        buying while the reading still sits at the running extreme (Munich
        2026-09-12, 22C at 15:56 local, 23C at 16:20; Chicago the same
        afternoon, 84.9F at 14:42 local, 87.1F later) is buying the peak
        before it has formed. The reversal test: the current reading has
        retreated from the running extreme by at least
        `paper_probabilistic_extreme_reversal_degrees` (market unit) and has
        held there for `..._reversal_seconds`. The hold timer is per token
        and resets the moment the reading climbs back, so a single cool
        reading between two warm ones never opens the gate.
        """

        extrema = candidate.primary_extrema or candidate.extrema
        latest = extrema.latest_temperature_celsius
        if latest is None:
            self._extreme_reversal_since.pop(candidate.token_id, None)
            return False
        local_hour = now.astimezone(ZoneInfo(candidate.spec.timezone or "UTC")).hour
        hour_floor = (
            self._settings.paper_probabilistic_extreme_reversal_min_local_hour_maximum
            if candidate.represented.kind == "maximum"
            else self._settings.paper_probabilistic_extreme_reversal_min_local_hour_minimum
        )
        if local_hour < hour_floor:
            # A pre-dawn or morning dip is not the day's extreme passing
            # (Seattle 2026-09-13: 55F overnight, 54F from 05:53, bought at
            # 10:09 with the afternoon still to come).
            self._extreme_reversal_since.pop(candidate.token_id, None)
            return False
        unit = candidate.represented.unit
        reading = celsius_to_unit(latest, unit)
        margin = self._settings.paper_probabilistic_extreme_reversal_degrees
        if candidate.represented.kind == "maximum":
            retreated = reading <= celsius_to_unit(extrema.maximum_celsius, unit) - margin
        else:
            retreated = reading >= celsius_to_unit(extrema.minimum_celsius, unit) + margin
        if not retreated:
            self._extreme_reversal_since.pop(candidate.token_id, None)
            return False
        since = self._extreme_reversal_since.setdefault(candidate.token_id, now)
        return (now - since).total_seconds() >= (
            self._settings.paper_probabilistic_extreme_reversal_seconds
        )

    @staticmethod
    def _forecast_probability_yes(candidate: PaperCandidate) -> Decimal | None:
        forecast = candidate.forecast
        if forecast is None or forecast.local_date != candidate.extrema.local_date:
            return None
        extremes = (
            forecast.member_maxima_celsius
            if candidate.represented.kind == "maximum"
            else forecast.member_minima_celsius
        )
        if not extremes:
            return None
        successes = 0
        for extreme in extremes:
            rounded = Decimal(round_half_up(celsius_to_unit(extreme, candidate.represented.unit)))
            if (candidate.represented.lower is None or rounded >= candidate.represented.lower) and (
                candidate.represented.upper is None or rounded <= candidate.represented.upper
            ):
                successes += 1
        # Jeffreys-style smoothing prevents a finite ensemble from claiming
        # literal certainty while allowing 119/119 agreement to exceed 0.995.
        return (Decimal(successes) + Decimal("0.5")) / (Decimal(len(extremes)) + Decimal(1))

    def _entry_order(
        self,
        candidate: PaperCandidate,
        signal: PaperSignal,
        now: datetime,
        *,
        reference_score: Decimal = Decimal("-999"),
    ) -> PaperOrder | None:
        # The ensemble forecast refreshes for every station in one batch, so
        # every candidate it newly qualifies becomes eligible in the same
        # instant -- the 7-city, same-second entry that established this. The
        # reference trader's own trades have a 1,768s median gap; a single
        # bad forecast refresh should not be able to open several of these
        # at once just because they all cleared their gates together.
        # Monotonic entries are untouched: those are paced by real, staggered
        # weather crossings, not a synchronized model refresh.
        if signal.probabilistic_entry and self._last_probabilistic_entry_at is not None:
            elapsed = (now - self._last_probabilistic_entry_at).total_seconds()
            if elapsed < self._settings.paper_probabilistic_entry_min_interval_seconds:
                return None
        ask = candidate.book.best_ask
        fee_rate = signal.taker_fee_rate
        if fee_rate is None:
            fee_rate = weather_taker_rate_at(now)
        limit = self._maker_limit(
            candidate.book,
            candidate.tick_size,
            self._maker_ceiling(
                signal.sealed_maker_entry,
                signal.model_probability,
                self._min_edge_for(signal.model_probability),
                fee_rate,
            ),
        )
        if limit is None or limit <= 0 or (ask is not None and limit >= ask):
            return None
        style_floor = (
            min(
                self._settings.paper_monotonic_entry_floor,
                self._settings.paper_anomaly_entry_floor,
            )
            if self._is_observation_cross_signal(signal)
            else (
                self._settings.paper_ensemble_entry_floor
                if signal.model_version != self._intraday_model.version
                else self._settings.paper_reference_entry_floor
            )
        )
        city_deployed = sum(
            (
                position.cost_basis
                for position in self.positions.values()
                if position.city == signal.city
            ),
            Decimal(0),
        ) + sum(
            (
                self._reserved_cost(order)
                for order in self.orders.values()
                if order.city == signal.city and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal(0),
        )
        city_date_deployed = sum(
            (
                position.cost_basis
                for position in self.positions.values()
                if position.city == signal.city and position.target_date == signal.target_date
            ),
            Decimal(0),
        ) + sum(
            (
                self._reserved_cost(order)
                for order in self.orders.values()
                if order.city == signal.city
                and order.target_date == signal.target_date
                and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal(0),
        )
        anomaly_entry = bool(
            self._is_observation_cross_signal(signal)
            and min(limit, ask if ask is not None else limit)
            < self._settings.paper_anomaly_entry_ceiling
        )
        # ``None`` means the single-source lane is not separately capped and
        # rides the general per-order cap, growing with realized profit.
        configured_single_source_cap = (
            self._settings.paper_first_mover_single_source_max_order_notional
        )
        single_source_cap = (
            self._lane_max_order_notional(configured_single_source_cap)
            if (
                signal.first_mover_tier == "single_source"
                and configured_single_source_cap is not None
            )
            else self._max_order_notional()
        )
        budget = min(
            self._max_order_notional(),
            single_source_cap,
            (
                self._settings.paper_anomaly_max_order_notional
                if anomaly_entry
                else self._max_order_notional()
            ),
            (
                # 2026-09-13: grows with realized profit like every other
                # lane's cap (user: "que las que mete pueda meter mucho más
                # dinero") -- this lane produces ~95% of fills and was the
                # only one still frozen at its base.
                self._probabilistic_cap(signal)
                if signal.probabilistic_entry
                else self._max_order_notional()
            ),
            (
                self._lane_max_order_notional(self._settings.paper_sealed_maker_max_order_notional)
                if signal.sealed_maker_entry
                else self._max_order_notional()
            ),
            (
                self._lane_max_order_notional(
                    self._settings.paper_monotonic_single_source_max_order_notional
                )
                if signal.single_source_monotonic_entry
                else self._max_order_notional()
            ),
            (
                self._lane_max_order_notional(
                    self._settings.paper_hold_to_resolution_max_order_notional
                )
                if signal.hold_to_resolution_entry
                else self._max_order_notional()
            ),
            self._available_to_deploy(),
            self._station_day_headroom(signal),
            max(
                Decimal(0),
                self._settings.paper_max_city_notional * self._bankroll_scale()
                - city_deployed,
            ),
            max(
                Decimal(0),
                self._settings.paper_max_city_date_notional * self._bankroll_scale()
                - city_date_deployed,
            ),
        )
        # Personalize within that ceiling by how good THIS bet's own edge is
        # (see `_edge_scaled_budget_fraction`) -- every per-lane cap above is
        # a ceiling different signals can approach differently, not a flat
        # size every signal in the lane should reach. Floored at whatever it
        # costs to clear this candidate's own minimum order size (never above
        # what was available before scaling) so a merely-adequate edge
        # shrinks the position instead of silently erasing an otherwise
        # authorized trade below the exchange's own minimum.
        # An anomaly entry rests a maker `limit` deep inside a thin book --
        # `ask` is None or sits at/above paper_exit_final for this lane by
        # construction, nothing like the price it actually pays. Using it
        # here would inflate the floor to several times the true per-share
        # cost (paper_max_entry_price ~0.99 vs a real anomaly limit that can
        # sit far below it), forcing the budget toward the full cap
        # regardless of edge-scaling. `limit` mirrors `sizing_price` below.
        sizing_reference_price = (
            limit
            if anomaly_entry
            else (ask if ask is not None else self._settings.paper_max_entry_price)
        )
        # Mirrors the minimum-notional check the immediate-entry path applies
        # below (paper_min_order_notional, waived only for a probabilistic or
        # first-mover single-source signal) -- without it, scaling down a
        # general-lane signal with a merely-adequate edge could shrink the
        # budget past its own share-count floor but still under the exchange
        # notional floor, so `allowed=True` yet zero shares actually trade.
        applicable_min_notional = (
            Decimal(0)
            if signal.first_mover_tier == "single_source" or signal.probabilistic_entry
            else self._settings.paper_min_order_notional
        )
        min_tradeable_notional = max(
            applicable_min_notional,
            candidate.min_order_size
            * (sizing_reference_price + taker_fee_per_share(sizing_reference_price, fee_rate)),
        )
        # An anomaly entry prices against a resting maker `limit`, not the
        # generic fair_price-minus-ask `net_edge` edge-scaling reads -- same
        # reasoning as the sealed-maker/hold-to-resolution exclusion already
        # in `_edge_scaled_budget_fraction`, just computed here since
        # `anomaly_entry` is a local to this function, not a PaperSignal
        # field (reusing the same local `limit`/`anomaly_entry` this
        # function already computes, rather than duplicating that maker-
        # price logic into signal generation, keeps one source of truth).
        edge_scaled_fraction = (
            Decimal("1.00") if anomaly_entry else self._edge_scaled_budget_fraction(signal)
        )
        budget = max(
            budget * edge_scaled_fraction,
            min(budget, min_tradeable_notional),
        )
        exit_depth = candidate.book.bid_depth_at_or_above(self._settings.paper_exit_final)
        entry_depth = candidate.book.ask_depth_between(
            style_floor, self._settings.paper_max_entry_price
        )
        fast_capacity = min(exit_depth, entry_depth)
        fast_exit_ready = bool(
            ask is not None
            and style_floor <= ask <= self._settings.paper_max_entry_price
            and fast_capacity >= candidate.min_order_size
        )
        monotonic_flash_ready = bool(
            self._settings.paper_monotonic_flash_entry
            and self._is_observation_cross_signal(signal)
            and ask is not None
            and style_floor <= ask <= self._settings.paper_max_entry_price
            and (ask <= Decimal("0.98") or fast_capacity >= candidate.min_order_size)
        )
        forecast_model = signal.model_version not in {
            self.model_version,
            self._intraday_model.version,
        }
        forecast_round_trip_net = (
            self._settings.paper_exit_final
            - taker_fee_per_share(self._settings.paper_exit_final, fee_rate)
            - (ask if ask is not None else Decimal(1))
            - taker_fee_per_share(ask if ask is not None else Decimal(1), fee_rate)
        )
        forecast_flash_ready = bool(
            self._settings.paper_forecast_flash_entry
            and forecast_model
            and signal.model_probability >= self._settings.paper_forecast_min_probability
            and ask is not None
            and style_floor <= ask <= self._settings.paper_max_entry_price
            and entry_depth >= candidate.min_order_size
            and forecast_round_trip_net > 0
        )
        # The reference trader crosses the spread on this shape and holds
        # toward resolution; posting a passive maker bid below a thin
        # overnight ask just expires unfilled (maker_ttl_expired), which is
        # why an authorised probabilistic signal was not becoming a position.
        # Take the visible ask instead, sized to whatever depth is there --
        # the position is bounded by the per-lane drawdown stop, not by a
        # fast 0.99 flip. Everything upstream (station match, source
        # agreement, spread <= the lane ceiling, probability, round-trip
        # profit) has already gated it.
        probabilistic_taker = bool(
            self._settings.paper_probabilistic_entry_taker
            and self._settings.paper_forecast_flash_entry
            and signal.probabilistic_entry
            and ask is not None
            and style_floor <= ask <= self._settings.paper_max_entry_price
            and entry_depth >= candidate.min_order_size
            and forecast_round_trip_net > 0
        )
        # A physically sealed outcome whose only offer sits at ~0.99: the
        # sealed-maker lane rests a bid below it and almost always expires
        # unfilled. Settlement at 1.00 has no exit fee, so take the ask and
        # hold -- buy `ask` + taker fee, settle 1.00. Sealed + top-confidence
        # only; the outcome is already decided, so the risk is locked capital,
        # not a wrong call, and the price stop-loss still covers a bad seal.
        # This is the one immediate-entry path allowed to pay above
        # paper_max_entry_price (see the order's max_entry_price below), so it
        # is bounded instead by paper_sealed_settlement_max_ask and by the
        # settlement round-trip clearing paper_sealed_settlement_min_net_edge.
        settlement_round_trip_net = (
            Decimal(1)
            - (ask if ask is not None else Decimal(1))
            - taker_fee_per_share(ask if ask is not None else Decimal(1), fee_rate)
        )
        # `entry_depth` above stops at paper_max_entry_price (~0.985); this lane
        # deliberately reaches past it to the ~0.99 offer it intends to take.
        settlement_entry_depth = candidate.book.ask_depth_between(
            style_floor, self._settings.paper_sealed_settlement_max_ask
        )
        sealed_settlement_taker = bool(
            self._settings.paper_sealed_settlement_taker_enabled
            and signal.sealed_maker_entry
            and signal.model_probability
            >= self._settings.paper_strict_price_min_probability
            and ask is not None
            and style_floor <= ask <= self._settings.paper_sealed_settlement_max_ask
            and settlement_entry_depth >= candidate.min_order_size
            and settlement_round_trip_net
            >= self._settings.paper_sealed_settlement_min_net_edge
        )
        if sealed_settlement_taker:
            # Own size and a lane-wide cap (see paper_sealed_settlement_*).
            held = sum(
                (
                    position.cost_basis
                    for position in self.positions.values()
                    if position.average_entry >= Decimal("0.985")
                    and (position.first_mover_tier != "none" or position.confirming_sources
                         or position.model_probability >= self._settings.paper_strict_price_min_probability)
                ),
                Decimal(0),
            )
            if held >= self._settings.paper_sealed_settlement_max_total_notional:
                sealed_settlement_taker = False
            else:
                budget = min(
                    budget,
                    self._settings.paper_sealed_settlement_max_order_notional,
                    self._settings.paper_sealed_settlement_max_total_notional - held,
                )
        immediate_entry = (
            fast_exit_ready
            or monotonic_flash_ready
            or forecast_flash_ready
            or probabilistic_taker
            or sealed_settlement_taker
        )
        if immediate_entry and ask is not None:
            entry_all_in_price = ask + taker_fee_per_share(ask, fee_rate)
            executable_capacity = (
                fast_capacity
                if fast_exit_ready
                else settlement_entry_depth
                if sealed_settlement_taker
                else entry_depth
            )
            shares = min(budget / entry_all_in_price, executable_capacity).quantize(
                Decimal("0.0001"), rounding=ROUND_DOWN
            )
            minimum_notional = (
                Decimal(0)
                if signal.first_mover_tier == "single_source" or signal.probabilistic_entry
                else self._settings.paper_min_order_notional
            )
            if (
                shares < candidate.min_order_size
                or shares * entry_all_in_price + Decimal("0.01")
                < minimum_notional
            ):
                return None
            # A verified 0.99 exit turns this into a short-lived taker entry.
            limit = ask
        else:
            if self._settings.paper_require_fast_exit_liquidity:
                return None
            sizing_price = limit if anomaly_entry else self._settings.paper_max_entry_price
            maximum_all_in_price = sizing_price + taker_fee_per_share(sizing_price, fee_rate)
            shares = (budget / maximum_all_in_price).quantize(
                Decimal("0.0001"), rounding=ROUND_DOWN
            )
            minimum_notional = (
                Decimal(0)
                if signal.first_mover_tier == "single_source"
                else self._settings.paper_min_order_notional
            )
            if (
                shares < candidate.min_order_size
                or shares * maximum_all_in_price + Decimal("0.01")
                < minimum_notional
            ):
                return None
        if limit < style_floor:
            return None
        if not immediate_entry and ask is not None and limit >= ask:
            return None
        queue = Decimal(0) if immediate_entry else candidate.book.bids.get(limit, Decimal(0))
        order_id = self._id(signal.signal_id, "ENTRY", str(limit), str(shares))
        # 2026-09-11, explicit user request after measuring it: sealed_maker /
        # hold_to_resolution / single_source_monotonic have the exact same
        # shape as first_mover -- 0.07% fill rate across 4,272 historical
        # orders (3 filled), resting at ~0.92-0.99 for the full general TTL
        # before dying to maker_ttl_expired. Unlike first_mover this lane is
        # designed to hold through to settlement when it DOES fill, so this
        # is a deliberate strategy call the user made, not an automatic
        # extension of the first_mover fix.
        fast_release_entry = bool(
            signal.first_mover_tier != "none"
            or signal.sealed_maker_entry
            or signal.hold_to_resolution_entry
            or signal.single_source_monotonic_entry
        )
        ttl_deadline = now + timedelta(
            seconds=(
                self._settings.paper_first_mover_order_ttl_seconds
                if fast_release_entry
                else self._settings.paper_order_ttl_seconds
            )
        )
        weather_timestamp = (
            candidate.extrema.latest_observed_at or candidate.extrema.latest_received_at
        )
        weather_timestamp = max(
            weather_timestamp, candidate.extrema.freshness_observed_at or weather_timestamp
        )
        weather_deadline = weather_timestamp + timedelta(
            seconds=self._settings.paper_weather_max_age_seconds
        )
        expires_at = min(ttl_deadline, weather_deadline)
        expiry_reason: Literal["maker_ttl_expired", "weather_data_stale"] = (
            "weather_data_stale" if weather_deadline <= ttl_deadline else "maker_ttl_expired"
        )
        # Crossing a resting bid into the ask also incurs taker latency,
        # even when the strategy's passive wait is configured as zero.
        passive_wait = (
            0 if immediate_entry
            else self._settings.paper_first_mover_aggressive_after_seconds
            if fast_release_entry
            else self._settings.paper_aggressive_after_seconds
        )
        return PaperOrder(
            order_id=order_id,
            signal_id=signal.signal_id,
            market_id=signal.market_id,
            token_id=signal.token_id,
            title=signal.title,
            city=signal.city,
            target_date=signal.target_date,
            outcome=signal.outcome,
            side="BUY",
            purpose="ENTRY",
            limit_price=limit,
            original_shares=shares,
            remaining_shares=shares,
            queue_ahead_shares=queue,
            submitted_at=now,
            expires_at=expires_at,
            aggressive_after=(
                None
                if anomaly_entry and not monotonic_flash_ready
                else now + timedelta(
                    seconds=passive_wait,
                    milliseconds=self._settings.paper_taker_simulation_latency_ms,
                )
            ),
            taker_only=immediate_entry,
            model_probability=signal.model_probability,
            probabilistic_entry=signal.probabilistic_entry,
            taker_fee_rate=fee_rate,
            minimum_entry_price=style_floor,
            max_entry_price=(
                limit
                if (anomaly_entry or immediate_entry)
                else self._settings.paper_max_entry_price
            ),
            expiry_reason=expiry_reason,
            book_hash_at_submit=candidate.book.snapshot_hash,
            last_level_size=candidate.book.bids.get(limit, Decimal(0)),
            station_id=signal.station_id,
            quick_exit_probability=signal.quick_exit_probability,
            quick_exit_expected_seconds=signal.quick_exit_expected_seconds,
            first_mover_tier=signal.first_mover_tier,
            confirming_sources=signal.confirming_sources,
            monotonic_at_submit=not signal.probabilistic_entry,
            reference_score=reference_score,
            sealed_settlement_entry=sealed_settlement_taker,
        )

    def _revalidate_resting_entry(
        self,
        order: PaperOrder,
        book: LocalOrderBook,
        candidate: PaperCandidate | None,
    ) -> str | None:
        """Why a resting entry bid should be pulled, or None to leave it.

        An order now rests for minutes rather than seconds, which is the only
        way a passive bid ever gets hit -- and that same patience is what
        exposes it to being filled by someone who knows something we do not.
        These two checks are what make the longer rest defensible; without them
        the extra lifetime is pure adverse selection.
        """

        best_ask = min(book.asks) if book.asks else None
        if (
            best_ask is not None
            and best_ask
            < order.limit_price - self._settings.paper_entry_reprice_cancel_margin
        ):
            # The market is offering to sell below our own bid. Whatever the
            # thesis was, a fill at our price is now worse than the market's,
            # so the bid has stopped being an opportunity and become a target.
            return "entry_book_repriced_against_us"
        if (
            order.monotonic_at_submit
            and candidate is not None
            and not self._position_data_still_supports_outcome(candidate)
            # A single_source/two_source seal lives in the secondary readings,
            # which `_position_data_still_supports_outcome` does not consult --
            # it was written for the stop-loss exemption, where only the
            # primary and the entry's own station count. Cancelling on its
            # verdict alone would retire every secondary-sealed order the
            # moment it was posted.
            and not any(
                self._outcome_is_monotonic_for_extrema(candidate, extrema)
                for extrema in (candidate.secondary_extrema or ())
            )
        ):
            # The station's own reading reversed. This is the one thing that can
            # falsify a monotonic entry, and over a multi-minute rest it has the
            # time to happen -- a correction, a revised report, a late row.
            return "entry_observation_reversed"
        return None

    def _contract_still_supports_order(
        self, order: PaperOrder, candidate: PaperCandidate | None, now: datetime
    ) -> bool:
        if (
            order.probabilistic_entry or not order.monotonic_at_submit
            or candidate is None or candidate.primary_extrema is None
            or candidate.market.market_id != order.market_id
            or candidate.outcome != order.outcome
            or candidate.spec.local_date != order.target_date
            or candidate.spec.station_id != order.station_id
            or not self._contract_matches(candidate, now)
        ):
            return False
        _, fresh, disagreement = self._primary_status(candidate, now)
        return fresh and not disagreement and self._outcome_is_monotonic_for_extrema(
            candidate, candidate.primary_extrema
        )

    def _process_orders(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        trades: list[MarketTrade],
        *,
        order_ids: set[str] | None = None,
        cancel_missing_books: bool = True,
        candidates_by_token: dict[str, PaperCandidate] | None = None,
    ) -> None:
        for order_id, order in list(self.orders.items()):
            if order_ids is not None and order_id not in order_ids:
                continue
            if order.status not in {"OPEN", "PARTIAL"}:
                continue
            if order.side != "BUY" or order.purpose != "ENTRY":
                continue
            if (
                not order.monotonic_at_submit
                and not self._settings.paper_forecast_ensemble_enabled
                and self._settings.paper_require_monotonic_confirmation
            ):
                self.orders[order_id] = order.model_copy(update={
                    "status": "CANCELLED", "cancel_reason": "forecast_entries_disabled",
                })
                continue
            current_candidate = (candidates_by_token or {}).get(order.token_id)
            if current_candidate is not None:
                rate = current_candidate.market.taker_fee_rate
                if rate is None:
                    rate = weather_taker_rate_at(now)
                if order.taker_fee_rate != rate:
                    order = order.model_copy(update={"taker_fee_rate": rate})
            expired = now >= order.expires_at
            book = books.get(order.token_id)
            if expired and (book is None or not book.synchronized):
                self.orders[order_id] = order.model_copy(
                    update={"status": "EXPIRED", "cancel_reason": order.expiry_reason}
                )
                continue
            if book is None or not book.synchronized:
                if not cancel_missing_books:
                    continue
                self.orders[order_id] = order.model_copy(
                    update={
                        "status": "CANCELLED",
                        "cancel_reason": "orderbook_unavailable",
                    }
                )
                continue
            if (
                self._settings.paper_require_contractual_seal
                and not self._contract_still_supports_order(order, current_candidate, now)
            ):
                self.orders[order_id] = order.model_copy(
                    update={"status": "CANCELLED", "cancel_reason": "contractual_seal_required"}
                )
                continue
            if not expired:
                pull_reason = self._revalidate_resting_entry(
                    order,
                    book,
                    current_candidate,
                )
                if pull_reason is not None:
                    self.orders[order_id] = order.model_copy(
                        update={"status": "CANCELLED", "cancel_reason": pull_reason}
                    )
                    continue
            current_level = book.bids.get(order.limit_price, Decimal(0))
            queue = order.queue_ahead_shares
            executable = Decimal(0)
            for trade in (() if order.taker_only else trades):
                if (
                    trade.token_id != order.token_id
                    or trade.side != "SELL"
                    or trade.traded_at < order.submitted_at
                    # A trade that printed while the order was still live fills
                    # it. Expiring first and discarding the batch, as this used
                    # to do, silently dropped every fill that landed between
                    # two ticks -- the order was in the book when the seller
                    # arrived, so the fill is real.
                    or trade.traded_at >= order.expires_at
                    or trade.price > order.limit_price
                ):
                    continue
                if trade.price < order.limit_price:
                    # The print crossed our price level, but only its reported
                    # size is evidence of liquidity available to the paper order.
                    executable += trade.size
                    queue = Decimal(0)
                    continue
                queue_consumed = min(queue, trade.size)
                queue -= queue_consumed
                executable += max(Decimal(0), trade.size - queue_consumed)
            filled = min(order.remaining_shares, executable)
            if filled > 0 and not self._fill_entry(
                order,
                filled,
                order.limit_price,
                now,
                taker=False,
            ):
                filled = Decimal(0)
            remaining_after_maker = order.remaining_shares - filled
            consumed_depth = order.taker_consumed_depth
            book_confirmed_ms = self._fresh_entry_book_timestamp(book, now)
            if (
                remaining_after_maker > 0
                and not expired
                and order.aggressive_after is not None
                and now >= order.aggressive_after
                and book_confirmed_ms is not None
                and (
                    not self._settings.paper_taker_simulation_latency_ms
                    or book_confirmed_ms >= int(order.aggressive_after.timestamp() * 1000)
                )
            ):
                # A new heartbeat, or a change at another price, does not
                # replenish the shares already consumed at this ask level.
                consumed_depth = {
                    price: min(consumed, book.asks[price])
                    for price, consumed in consumed_depth.items() if price in book.asks
                }
                for price, level_size in sorted(book.asks.items()):
                    if price > order.max_entry_price:
                        break
                    if price < order.minimum_entry_price:
                        continue
                    fee = taker_fee_per_share(price, self._order_fee_rate(order))
                    net_edge = order.model_probability - price - fee - Decimal("0.003")
                    high_confidence = (
                        order.model_probability
                        >= self._settings.paper_high_confidence_min_probability
                    )
                    required_edge = (
                        self._settings.paper_high_confidence_min_net_edge
                        if high_confidence
                        else self._settings.paper_min_edge
                    )
                    required_probability = self._settings.paper_min_probability
                    if order.probabilistic_entry:
                        # Same bar that admitted the order (see the field).
                        required_edge = self._settings.paper_probabilistic_entry_min_net_edge
                        required_probability = (
                            self._settings.paper_probabilistic_entry_min_probability
                        )
                    if (
                        order.model_probability < required_probability
                        or net_edge < required_edge
                    ):
                        continue
                    available = level_size - consumed_depth.get(price, Decimal(0))
                    taker_shares = min(remaining_after_maker, available)
                    if taker_shares <= 0:
                        continue
                    if not self._fill_entry(
                        order,
                        taker_shares,
                        price,
                        now,
                        taker=True,
                    ):
                        break
                    filled += taker_shares
                    remaining_after_maker -= taker_shares
                    consumed_depth[price] = consumed_depth.get(price, Decimal(0)) + taker_shares
                    if remaining_after_maker <= 0:
                        break
            remaining = order.remaining_shares - filled
            status = "FILLED" if remaining == 0 else ("PARTIAL" if filled > 0 else order.status)
            update: dict[str, object] = {
                "remaining_shares": remaining,
                "queue_ahead_shares": queue,
                "last_level_size": current_level,
                "taker_consumed_depth": consumed_depth,
                "status": status,
            }
            if expired and status != "FILLED":
                # Retire it now that the fills it earned while live are booked.
                update["status"] = "EXPIRED"
                update["cancel_reason"] = order.expiry_reason
            self.orders[order_id] = order.model_copy(update=update)

    def _fresh_entry_book_timestamp(self, book: LocalOrderBook, now: datetime) -> int | None:
        now_ms = int(now.timestamp() * 1000)
        received_ms = book.validated_at_ms or book.received_at_ms
        if received_ms is None or received_ms > now_ms + 1000:
            received_ms = book.timestamp_ms
        if (
            received_ms is not None
            and -1000 <= now_ms - received_ms <= self._settings.paper_entry_book_max_age_seconds * 1000
        ):
            return received_ms
        return None

    def _fill_entry(
        self,
        order: PaperOrder,
        shares: Decimal,
        price: Decimal,
        now: datetime,
        *,
        taker: bool,
    ) -> bool:
        fee = shares * taker_fee_per_share(price, self._order_fee_rate(order)) if taker else Decimal(0)
        cost = shares * price + fee
        if cost > self.cash:
            return False
        self.cash -= cost
        self.fills_today += 1
        position = self.positions.get(order.market_id)
        if position is None:
            self.positions[order.market_id] = PaperPosition(
                position_id=self._id("position", order.market_id),
                market_id=order.market_id,
                token_id=order.token_id,
                title=order.title,
                city=order.city,
                target_date=order.target_date,
                outcome=order.outcome,
                opened_at=now,
                shares=shares,
                average_entry=cost / shares,
                cost_basis=cost,
                mark_price=price,
                unrealized_pnl=Decimal(0),
                entry_fees=fee,
                taker_fee_rate=order.taker_fee_rate,
                station_id=order.station_id,
                model_probability=order.model_probability,
                quick_exit_probability=order.quick_exit_probability,
                quick_exit_expected_seconds=order.quick_exit_expected_seconds,
                first_mover_tier=order.first_mover_tier,
                confirming_sources=order.confirming_sources,
                sealed_settlement_entry=order.sealed_settlement_entry,
            )
            return True
        total_shares = position.shares + shares
        total_cost = position.cost_basis + cost
        self.positions[order.market_id] = position.model_copy(
            update={
                "shares": total_shares,
                "cost_basis": total_cost,
                "average_entry": total_cost / total_shares,
                "entry_fees": position.entry_fees + fee,
                # A partial follow-on fill changes the inventory. Model the
                # live cancel/replace by re-arming one full-size 0.99 exit.
                "exit_order_submitted_at": None,
                "exit_queue_ahead_shares": Decimal(0),
                "station_id": position.station_id or order.station_id,
                "model_probability": position.model_probability,
                "quick_exit_probability": position.quick_exit_probability,
                "quick_exit_expected_seconds": position.quick_exit_expected_seconds,
            }
        )
        return True

    def _holds_for_settlement(self, position: PaperPosition) -> bool:
        """Whether this position should ride to actual Gamma settlement
        (1.00, or 0.00 if wrong) instead of being flipped to a market buyer
        near 0.99.

        True for a sealed-settlement-taker fill (see that field's docstring)
        and, more generally, for any position whose own entry price already
        sits at or above the fast lane's floor (paper_fast_entry_floor,
        0.97 by default): at that point the 0.99 flip only has a cent or two
        of margin left over the entry price, most of which per-share fee
        drag and rounding eat, while the settlement payout (1.00, no exit
        fee) keeps the rest. A cheaper hold-to-resolution entry (<=0.94, its
        own separate lane) is deliberately excluded -- there the 0.99 flip
        already captures most of the edge in seconds, and recycling that
        capital quickly into the next signal is worth more than the extra
        cent a multi-hour hold to settlement would add.
        """

        return bool(
            position.sealed_settlement_entry
            or position.average_entry >= self._settings.paper_fast_entry_floor
        )

    def _arm_exit_orders(self, books: dict[str, LocalOrderBook], now: datetime) -> None:
        """Post a paper GTC SELL for 100% of every filled position at 0.99 --
        or higher, if the position itself was filled above 0.99.

        `_sealed_maker_ceiling` can now price an entry above the flat 0.99
        (settlement-based economics, 2026-09-05), so a flat 0.99 exit target
        would flip a position back out for LESS than it cost the moment any
        bid reached 0.99 -- a guaranteed loss, not a profitable round trip.
        The London two_source loss (entry 0.99095, exit 0.99, -$0.03) was
        exactly this: `immediate_bid_ready` took the first 0.99 bid without
        ever checking it against what the position actually paid.
        """

        for market_id, position in list(self.positions.items()):
            if position.exit_order_submitted_at is not None:
                continue
            if self._holds_for_settlement(position):
                # Bought near 0.99 -- either through the sealed-settlement
                # taker or any other lane -- so little of the 0.99 flip's
                # edge is left over the entry price that it is worth more to
                # hold for the 1.00 settlement instead. Arming a sell at
                # entry + $0.001 here would give away nearly the entire edge
                # (2026-09-21, user-reported: a 0.983 entry sold at 0.99 six
                # seconds later for +$0.001 -- Tel Aviv). The price stop-loss
                # and reconcile_closed_market still protect and settle it;
                # only the competing GTC sell is skipped.
                continue
            target = max(
                self._settings.paper_exit_final,
                position.average_entry + Decimal("0.001"),
            )
            book = books.get(position.token_id)
            queue_ahead = (
                book.ask_depth_at_price(target)
                if book is not None and book.synchronized
                else Decimal(0)
            )
            self.positions[market_id] = position.model_copy(
                update={
                    "exit_order_submitted_at": now,
                    "exit_order_price": target,
                    "exit_queue_ahead_shares": queue_ahead,
                }
            )

    def _process_resting_exits(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        trades: list[MarketTrade],
    ) -> int:
        """Fill the full resting exit only after auditable BUY flow, at
        whatever price that exit was actually armed at (see `_arm_exit_orders`
        -- no longer always the flat 0.99, once an entry itself filled above
        it)."""

        closed = 0
        for market_id, position in list(self.positions.items()):
            submitted_at = position.exit_order_submitted_at
            if submitted_at is None:
                continue
            if (
                now - position.opened_at
            ).total_seconds() < self._settings.paper_exit_confirmation_seconds:
                continue
            target = position.exit_order_price
            queue = position.exit_queue_ahead_shares
            executable = Decimal(0)
            for trade in trades:
                if (
                    trade.token_id != position.token_id
                    or trade.side != "BUY"
                    or trade.traded_at < submitted_at
                    or trade.price < target
                ):
                    continue
                consumed = min(queue, trade.size)
                queue -= consumed
                executable += max(Decimal(0), trade.size - consumed)
            book = books.get(position.token_id)
            if book is not None and book.synchronized:
                # A cancellation ahead of our resting paper order shortens the
                # real FIFO queue even when no trade event is emitted. Never
                # increase the queue here: newly displayed asks arrived behind
                # an already-posted exit order.
                queue = min(
                    queue,
                    book.ask_depth_at_price(target),
                )
            if executable >= position.shares:
                self._close(
                    market_id,
                    position,
                    position.shares,
                    target,
                    now,
                    "full_gtc_exit_0.99",
                    taker=False,
                )
                closed += 1
            elif queue != position.exit_queue_ahead_shares:
                self.positions[market_id] = position.model_copy(
                    update={"exit_queue_ahead_shares": queue}
                )
        return closed

    def reprice_and_exit(
        self, books: dict[str, LocalOrderBook], now: datetime | None = None
    ) -> int:
        """React to fresh books and close only against full real 0.99 depth."""

        # No fresh weather candidates on this path, so the stop-loss's
        # data-reversal bypass below has nothing to check against and falls
        # back to its normal price-based behavior here -- it still gets the
        # bypass on the next full cycle()/market_update() call that does
        # carry candidates.
        return self._mark_and_exit(books, now or datetime.now(UTC))

    def reconcile_closed_market(
        self,
        market_id: str,
        outcome_prices: dict[str, Decimal],
        now: datetime | None = None,
    ) -> str:
        """Cancel stale entries and settle an unequivocally resolved market.

        ``outcome_prices`` must already come from a closed, final Gamma
        snapshot. Keeping that validation in the provider/runtime boundary
        prevents a transient last trade or an indicative 99c quote from being
        mistaken for official settlement.
        """

        decision_time = now or datetime.now(UTC)
        cancelled = False
        for order_id, order in list(self.orders.items()):
            if order.market_id == market_id and order.status in {"OPEN", "PARTIAL"}:
                self.orders[order_id] = order.model_copy(
                    update={
                        "status": "CANCELLED",
                        "cancel_reason": "market_closed",
                    }
                )
                cancelled = True
        position = self.positions.get(market_id)
        if position is None:
            return "orders_cancelled" if cancelled else "no_inventory"
        reported_price = outcome_prices.get(position.outcome.casefold())
        if reported_price is None:
            return "closed_unresolved_orders_cancelled" if cancelled else "closed_unresolved"
        if reported_price >= Decimal("0.999"):
            settlement_price = Decimal(1)
        elif reported_price <= Decimal("0.001"):
            settlement_price = Decimal(0)
        else:
            return "closed_unresolved_orders_cancelled" if cancelled else "closed_unresolved"
        self._close(
            market_id,
            position,
            position.shares,
            settlement_price,
            decision_time,
            (
                "market_resolution_win"
                if settlement_price == Decimal(1)
                else "market_resolution_loss"
            ),
        )
        return "settled_win" if settlement_price == Decimal(1) else "settled_loss"

    def _mark_and_exit(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        candidates_by_token: dict[str, PaperCandidate] | None = None,
    ) -> int:
        closed = 0
        for market_id, position in list(self.positions.items()):
            book = books.get(position.token_id)
            if book is None or not book.synchronized:
                continue
            candidate = (candidates_by_token or {}).get(position.token_id)
            if candidate is not None:
                rate = candidate.market.taker_fee_rate
                if rate is None:
                    rate = weather_taker_rate_at(now)
                if position.taker_fee_rate != rate:
                    position = position.model_copy(update={"taker_fee_rate": rate})
            target = position.exit_order_price
            best_bid = book.best_bid
            best_ask = book.best_ask
            mark = best_bid if best_bid is not None else position.mark_price
            exit_depth = book.bid_depth_at_or_above(target)
            received_at_ms = book.validated_at_ms or book.received_at_ms or book.timestamp_ms
            received_at = (
                datetime.fromtimestamp(received_at_ms / 1000, UTC)
                if received_at_ms is not None
                else None
            )
            updated = position.model_copy(
                update={
                    "mark_price": mark,
                    "unrealized_pnl": position.shares * mark
                    - self._exit_fee(position, position.shares, mark, now)
                    - position.cost_basis,
                    "best_bid": best_bid,
                    "best_ask": best_ask,
                    "exit_bid_depth": exit_depth,
                    "book_received_at": received_at,
                }
            )
            opened_timestamp_ms = int(position.opened_at.timestamp() * 1000)
            now_timestamp_ms = int(now.timestamp() * 1000)
            book_freshness_ms = book.validated_at_ms or book.received_at_ms
            if book_freshness_ms is None or book_freshness_ms > now_timestamp_ms + 1000:
                book_freshness_ms = book.timestamp_ms
            book_age_ms = (
                now_timestamp_ms - book_freshness_ms if book_freshness_ms is not None else None
            )
            confirmation_elapsed = (
                now - position.opened_at
            ).total_seconds() >= self._settings.paper_exit_confirmation_seconds
            fresh_post_entry_book = bool(
                book_freshness_ms is not None
                and book_freshness_ms > opened_timestamp_ms
                and book_age_ms is not None
                and -1000 <= book_age_ms <= self._settings.paper_exit_book_max_age_seconds * 1000
            )
            immediate_bid_ready = bool(
                self._settings.paper_exit_use_immediate_bid
                and not self._holds_for_settlement(position)
                and best_bid is not None
                and best_bid >= target
                and exit_depth >= updated.shares
                and confirmation_elapsed
                and fresh_post_entry_book
            )
            # Protective stop-loss: only a *fresh* book can start or extend the
            # countdown, so one stale/erroneous snapshot can't fake a hold.
            # A stale tick simply pauses the clock rather than resetting it,
            # since it carries no information either way.
            #
            # A thin, illiquid book pushing the mark down is not evidence the
            # trade is wrong -- it just means few counterparties are quoting
            # right now. The KLGA NYC position proved this: NOAA recorded
            # 78.8F twice, never revised it, and the stop-loss still fired on
            # a temporary bid collapse. When this cycle carries a fresh
            # candidate for the position's token and its station data still
            # supports the entry, the price-based countdown is bypassed
            # entirely -- only the station's own reading reversing should
            # override a monotonic-confirmed entry, not the market's mood.
            # Falls back to the normal price-based behavior whenever no
            # candidate is available this cycle (e.g. reprice_and_exit's
            # books-only path) so the position is never left unprotected.
            data_still_supports_entry = bool(
                candidate is not None
                and self._position_data_still_supports_outcome(candidate)
            )
            entered_on_seal = bool(
                position.first_mover_tier != "none" or position.confirming_sources
            )
            # The probabilistic-lane counterpart of `data_still_supports_entry`
            # above: a monotonic-confirmed entry never qualifies here (physical
            # certainty either holds or it doesn't -- see
            # `_position_data_still_supports_outcome`), so a probabilistic
            # entry got zero protection from a pure liquidity air pocket until
            # this was added. See `_forecast_data_still_supports_outcome` for
            # the Shanghai 2026-09-06 case that forced the point: a 52-second
            # round trip to a near-total loss while the station reading never
            # moved against the bet.
            forecast_data_still_supports_entry = bool(
                not entered_on_seal
                and candidate is not None
                and self._forecast_data_still_supports_outcome(candidate)
            )
            # A third, narrower bridge for two-sided bands specifically (see
            # `_band_reading_locked_by_reversal`): a band can never earn
            # `data_still_supports_entry` (monotonic certainty is structurally
            # unreachable for it) and the forecast ensemble can lag well
            # behind a physically-settled reading, so this checks the
            # station's own instantaneous reading directly.
            band_reading_locked = bool(
                not entered_on_seal
                and candidate is not None
                and self._band_reading_locked_by_reversal(candidate)
            )
            # Time-capped safety net for a sealed hold that never flipped to
            # 0.99. Normally such a position rides to settlement at 1.00 and the
            # price-based stop-loss stays disabled while the station reading
            # still supports it. The gap: a seal that has quietly lapsed (a
            # fresh cycle no longer confirms it) but whose bid has not yet
            # fallen to the stop-loss threshold would otherwise sit unbounded.
            # Past this age, with a fresh informative cycle showing the seal
            # unsupported and no 0.99 buyer, take the live bid now. Only touches
            # positions that entered on a seal/first-mover confirmation.
            hold_cap_seconds = self._settings.paper_hold_to_resolution_max_hold_seconds
            if (
                hold_cap_seconds > 0
                and entered_on_seal
                and confirmation_elapsed
                and candidate is not None
                and not data_still_supports_entry
                and fresh_post_entry_book
                and best_bid is not None
                and best_bid < self._settings.paper_exit_final
                and (now - position.opened_at).total_seconds() >= hold_cap_seconds
            ):
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    best_bid,
                    now,
                    "hold_to_resolution_seal_lapsed_exit",
                )
                closed += 1
                continue
            # A forecast (non-sealed) position is exited on the thermometer,
            # not on the tape: if the station reading has actually made the
            # outcome impossible, the bet is dead and there is nothing to wait
            # for. Beijing 2026-09-06 is why -- a 12-point price drawdown cut
            # it at -15.85% while the observed maximum was 31C against a 32C
            # strike, so the position was still live (the market itself still
            # rated it ~75%) and only the price had moved.
            if (
                not entered_on_seal
                and candidate is not None
                and self._position_data_contradicts_outcome(candidate)
                and fresh_post_entry_book
                and best_bid is not None
                and confirmation_elapsed
            ):
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    best_bid,
                    now,
                    "forecast_invalidated_exit",
                )
                closed += 1
                continue
            # The forecast that priced this position has been disproven by
            # today's readings (Atlanta 2026-11-24): leave at the bid instead
            # of riding an unpriced bet to settlement. A reading that already
            # seals the outcome, or a locked band, keeps the position.
            if (
                self._settings.paper_probabilistic_off_track_exit_enabled
                and not entered_on_seal
                and candidate is not None
                and not data_still_supports_entry
                and not band_reading_locked
                and fresh_post_entry_book
                and best_bid is not None
                and confirmation_elapsed
                and self._off_track_threatens_position(candidate)
            ):
                off_track_floor = (
                    position.average_entry
                    - self._settings.paper_probabilistic_off_track_exit_max_loss
                )
                if best_bid >= off_track_floor:
                    self._close(
                        market_id,
                        updated,
                        updated.shares,
                        best_bid,
                        now,
                        "forecast_off_track_exit",
                    )
                    closed += 1
                    continue
                # Air pocket: rest the exit at the floor; the next cycle sells
                # as soon as a buyer reaches it, and the target returns to
                # 0.99 if the forecast catches up first.
                self.positions[market_id] = updated.model_copy(
                    update={
                        "exit_order_price": max(off_track_floor, Decimal("0.01")),
                        "exit_status": "off_track_resting_at_floor",
                    }
                )
                continue
            # The price-based drawdown stop for forecast entries is opt-in now
            # (`paper_probabilistic_entry_max_drawdown`, default 0 = off); the
            # deep absolute floor below still backstops a genuine collapse.
            drawdown = self._settings.paper_probabilistic_entry_max_drawdown
            stop_loss_since = position.stop_loss_since
            stop_loss_ready = False
            stop_floor = (
                position.average_entry
                - drawdown
                - self._settings.paper_stop_loss_max_slippage
            )
            # The drawdown band is the forecast lane's loss cap: the ensemble
            # cannot shield it (the ensemble is what is wrong when such an
            # entry goes bad); only a sealed station reading or a locked band
            # can.
            # A breach needs the market to have actually REPRICED, not just a
            # bid that vanished: on these thin books the best bid routinely
            # drops 20-40 points for a minute while the ask never moves
            # (Shanghai 2026-09-06, bid 0.24 under an ask still at 0.80). If
            # buyers can still not get in below what we paid minus half the
            # band, nobody is selling the outcome cheaper -- that is an air
            # pocket, and selling into it is the whipsaw the user asked
            # about. No ask at all cannot prove either way, so it counts as a
            # breach (fail safe).
            drawdown_breached = bool(
                not entered_on_seal
                and drawdown > 0
                and fresh_post_entry_book
                and best_bid is not None
                and best_bid <= position.average_entry - drawdown
                and (
                    best_ask is None
                    or best_ask <= position.average_entry - drawdown / 2
                )
            )
            # A stop that could not execute (see below) left the exit order
            # resting at the floor; once the breach is gone -- the ask came
            # back, or the station sealed the outcome -- the order goes back
            # to the normal 0.99 target so a recovery is not sold cheap.
            if target < self._settings.paper_exit_final and (
                not drawdown_breached or data_still_supports_entry or band_reading_locked
            ):
                target = self._settings.paper_exit_final
                updated = updated.model_copy(update={"exit_order_price": target})
                exit_depth = book.bid_depth_at_or_above(target)
                immediate_bid_ready = False
            if self._settings.paper_stop_loss_enabled and confirmation_elapsed:
                if (
                    data_still_supports_entry
                    or band_reading_locked
                    or (forecast_data_still_supports_entry and not drawdown_breached)
                ):
                    stop_loss_since = None
                elif drawdown_breached or (
                    fresh_post_entry_book
                    and best_bid is not None
                    and best_bid <= self._settings.paper_stop_loss_price
                ):
                    # Either the forecast-lane band was breached on both sides
                    # of the book, or the deep absolute floor was hit (which
                    # needs no repricing proof: a bid that low is the loss).
                    if stop_loss_since is None:
                        stop_loss_since = now
                    elapsed = (now - stop_loss_since).total_seconds()
                    stop_loss_ready = (
                        elapsed >= self._settings.paper_stop_loss_confirmation_seconds
                    )
                elif fresh_post_entry_book:
                    stop_loss_since = None
            updated = updated.model_copy(update={"stop_loss_since": stop_loss_since})
            if stop_loss_ready and best_bid is not None:
                if entered_on_seal or drawdown <= 0 or best_bid >= stop_floor:
                    self._close(
                        market_id,
                        updated,
                        updated.shares,
                        best_bid,
                        now,
                        "stop_loss_protective_exit",
                    )
                    closed += 1
                    continue
                # Air pocket under the band (Miami 2026-09-14: bid 0.51 under
                # an entry at 0.97): do not dump into it. Rest the exit at the
                # floor instead; `immediate_bid_ready` below sells the moment
                # a real buyer reaches it, and the target snaps back to 0.99
                # if the breach clears first.
                if target > stop_floor:
                    target = stop_floor
                    updated = updated.model_copy(
                        update={"exit_order_price": target, "exit_status": "stop_resting_at_floor"}
                    )
                    self.positions[market_id] = updated
                    continue
            if not confirmation_elapsed:
                exit_status = "confirming_entry"
            elif not fresh_post_entry_book:
                exit_status = "waiting_fresh_book"
            elif target < self._settings.paper_exit_final and not immediate_bid_ready:
                exit_status = "stop_resting_at_floor"
            elif immediate_bid_ready:
                # This is an executable FOK-style path. The passive ask queue
                # shown in telemetry is irrelevant once a complete real bid
                # is visible; waiting for a maker trade would add latency.
                exit_status = "executable_0.99_taker"
            elif best_bid is None or best_bid < target:
                exit_status = "waiting_buyer_0.99"
            elif exit_depth < updated.shares:
                exit_status = "waiting_full_depth_0.99"
            else:
                exit_status = "executable_0.99"
            updated = updated.model_copy(update={"exit_status": exit_status})
            if immediate_bid_ready:
                # Liquidate the complete position only at the reference's
                # final target after a separately refreshed book confirms the
                # FOK-sized buyer. The entry snapshot cannot fill both legs.
                floored = target < self._settings.paper_exit_final
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    (best_bid if floored and best_bid is not None else target),
                    now,
                    "stop_loss_limit_exit" if floored else "full_exit_0.99",
                )
                closed += 1
            else:
                self.positions[market_id] = updated
        return closed

    def _close(
        self,
        market_id: str,
        position: PaperPosition,
        shares: Decimal,
        price: Decimal,
        now: datetime,
        reason: str,
        *,
        taker: bool = True,
    ) -> None:
        if shares <= 0:
            return
        allocated_cost = position.cost_basis * shares / position.shares
        allocated_entry_fee = position.entry_fees * shares / position.shares
        exit_fee = self._exit_fee(position, shares, price, now) if taker else Decimal(0)
        proceeds = shares * price - exit_fee
        pnl = proceeds - allocated_cost
        self.cash += proceeds
        self.realized_pnl += pnl
        self.high_water_realized_profit = max(
            self.high_water_realized_profit, self.realized_pnl, Decimal(0)
        )
        self.wins += int(pnl > 0)
        self.losses += int(pnl < 0)
        self.fills_today += 1
        self._record_ladder_outcome(pnl)
        self.closed_trades.append(
            PaperClosedTrade(
                trade_id=self._id(market_id, now.isoformat(), str(shares)),
                market_id=market_id,
                token_id=position.token_id,
                title=position.title,
                city=position.city,
                target_date=position.target_date,
                outcome=position.outcome,
                entry_average=position.average_entry,
                exit_price=price,
                shares=shares,
                pnl=pnl,
                closed_at=now,
                reason=reason,
                opened_at=position.opened_at,
                hold_seconds=Decimal(str((now - position.opened_at).total_seconds())),
                entry_fee=allocated_entry_fee,
                exit_fee=exit_fee,
                station_id=position.station_id,
                model_probability=position.model_probability,
                first_mover_tier=position.first_mover_tier,
                confirming_sources=position.confirming_sources,
            )
        )
        trade = self.closed_trades[-1]
        self.analytics.observe_exit(
            trial_id=position.position_id,
            city=trade.city,
            station_id=trade.station_id,
            entry_price=trade.entry_average,
            exit_price=trade.exit_price,
            hold_seconds=trade.hold_seconds,
        )
        if reason in {"market_resolution_win", "market_resolution_loss"}:
            self.analytics.observe_resolution(
                probability=trade.model_probability,
                city=trade.city,
                station_id=trade.station_id,
                success=price >= Decimal("1"),
            )
        remaining = position.shares - shares
        if remaining <= 0:
            del self.positions[market_id]
        else:
            remaining_cost = position.cost_basis - allocated_cost
            remaining_entry_fees = position.entry_fees - allocated_entry_fee
            self.positions[market_id] = position.model_copy(
                update={
                    "shares": remaining,
                    "cost_basis": remaining_cost,
                    "entry_fees": remaining_entry_fees,
                    "mark_price": price,
                    "unrealized_pnl": remaining * price
                    - self._exit_fee(position, remaining, price, now)
                    - remaining_cost,
                    "realized_pnl": position.realized_pnl + pnl,
                    "first_exit_completed": True,
                }
            )

    def account(self, now: datetime | None = None) -> PaperAccount:
        timestamp = now or datetime.now(UTC)
        deployed = sum((position.cost_basis for position in self.positions.values()), Decimal(0))
        reserved = self._reserved_for_orders()
        unrealized = sum(
            (position.unrealized_pnl for position in self.positions.values()),
            Decimal(0),
        )
        equity = self.cash + sum(
            (position.shares * position.mark_price for position in self.positions.values()),
            Decimal(0),
        )
        deploy_limit = self._deploy_limit()
        reserve = self._reserve()
        return PaperAccount(
            updated_at=timestamp,
            starting_bankroll=self._settings.paper_bankroll,
            cash=self.cash,
            equity=equity,
            deploy_limit=deploy_limit,
            reserve=reserve,
            unallocated_cash=max(Decimal(0), equity - deploy_limit - reserve),
            deployed=deployed,
            reserved_for_orders=reserved,
            available_to_deploy=self._available_to_deploy(),
            realized_pnl=self.realized_pnl - self.metrics_realized_baseline,
            unrealized_pnl=unrealized,
            high_water_realized_profit=self.high_water_realized_profit,
            open_positions=len(self.positions),
            open_orders=sum(order.status in {"OPEN", "PARTIAL"} for order in self.orders.values()),
            wins=self.wins,
            losses=self.losses,
            signals_today=sum(
                signal.generated_at.date() == timestamp.date() and signal.allowed
                for signal in self.signals
            ),
            fills_today=self.fills_today,
            last_cycle_at=self.last_cycle_at,
            last_weather_at=self.last_weather_at,
            last_error=self.last_error,
        )

    def _available_to_deploy(self) -> Decimal:
        deployed = sum((position.cost_basis for position in self.positions.values()), Decimal(0))
        reserved = self._reserved_for_orders()
        return max(
            Decimal(0),
            min(
                self._deploy_limit() - deployed - reserved,
                self.cash - self._reserve() - reserved,
            ),
        )

    def _preempt_for_better_signal(self, candidate_score: Decimal, now: datetime) -> None:
        """Compare before spending, the other direction: a demonstrably

        better signal that showed up with nowhere to put its money gets to
        bump a weaker resting order instead of being skipped outright.

        Measured 2026-09-11/12: capital kept landing on whichever signal
        happened to arrive first, not the best one, because signals compete
        for the shared budget across separate `_evaluate_entries` calls
        (one per book update) that never see each other. Holding every
        signal for a few seconds to compare them head-on would also delay
        the fast lanes (first_mover, sealed_settlement_taker) that were just
        sped up on purpose -- so this compares the other way instead: only
        when a strong new signal has nowhere to go, look at what is already
        resting and ask whether it deserves its spot more.

        Deliberately narrow, so a bad comparison can only cost a little:
        - Never touches `first_mover_*` orders -- they already cycle out in
          ~30s on their own and are racing a clock, not worth disturbing.
        - Never touches anything younger than
          `paper_capital_preemption_protect_seconds` -- a brand-new order
          gets a real chance before being judged, not an instant bump.
        - Requires the new signal to beat the weakest eligible order by at
          least `paper_capital_preemption_min_score_margin`, not just any
          amount -- a coin-flip difference is not worth the churn.
        - Rate-limited by `paper_capital_preemption_cooldown_seconds` so one
          strong signal cannot cascade into cancelling several orders back
          to back.
        - Cancels at most one order per call -- exactly enough to make room
          for the signal that triggered the comparison, not a clearance sale.
        """

        if (
            self._last_preemption_at is not None
            and (now - self._last_preemption_at).total_seconds()
            < self._settings.paper_capital_preemption_cooldown_seconds
        ):
            return
        protect_seconds = self._settings.paper_capital_preemption_protect_seconds
        margin = self._settings.paper_capital_preemption_min_score_margin
        eligible = [
            order
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and order.status == "OPEN"
            and order.first_mover_tier == "none"
            and (now - order.submitted_at).total_seconds() >= protect_seconds
            and candidate_score - order.reference_score >= margin
        ]
        if not eligible:
            return
        weakest = min(eligible, key=lambda order: order.reference_score)
        self.orders[weakest.order_id] = weakest.model_copy(
            update={"status": "CANCELLED", "cancel_reason": "preempted_by_better_signal"}
        )
        self._last_preemption_at = now

    def _reserved_for_orders(self) -> Decimal:
        # Only the handful of OPEN/PARTIAL orders contribute, but finding them
        # means walking every order ever created. `_available_to_deploy` calls
        # this once per candidate inside `_signal`, so the result is memoised
        # against the order book's own mutation counter -- any write to
        # `self.orders` bumps that counter and invalidates this by
        # construction (see _VersionedOrders).
        version = self.orders.version
        cached = self._reserved_for_orders_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        reserved = sum(
            (
                self._reserved_cost(order)
                for order in self.orders.values()
                if order.side == "BUY" and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal(0),
        )
        self._reserved_for_orders_cache = (version, reserved)
        return reserved

    def _daily_entry_count(self, now: datetime) -> int:
        # Same shape as `_entered_markets_today`: one `astimezone()` per order
        # over the whole book, and that book never shrinks. Measured
        # 2026-09-11 on the live VPS profiler as one of the hottest frames on
        # an already-saturated core -- `_evaluate_entries` calls this (and
        # `_daily_value_entry_count` below) on every synchronized book
        # update, not once per cycle, so an unmemoised full scan over
        # thousands of historical orders repeats constantly. Memoised on the
        # same (order-book version, operator date) key as its siblings.
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        key = (self.orders.version, target_date)
        cached = self._daily_entry_count_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        count = sum(
            1
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and order.submitted_at.astimezone(timezone).date() == target_date
            and (
                order.status in {"OPEN", "PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        )
        self._daily_entry_count_cache = (key, count)
        return count

    def _daily_value_entry_count(self, now: datetime) -> int:
        """Count filled/open lower-priced entries for the operator's day.

        The submitted limit is the executable price actually risked. A maker
        order resting one tick below a 70–96c ask is therefore classified as a
        value entry too. Unfilled expired orders do not consume the quota.
        """

        # Same memoisation as `_daily_entry_count` above, same reason. The
        # value/ceiling settings are fixed for the process's lifetime, so the
        # (order-book version, date) key is still sufficient.
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        key = (self.orders.version, target_date)
        cached = self._daily_value_entry_count_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        value_floor = self._settings.paper_anomaly_entry_ceiling
        value_ceiling = self._settings.paper_fast_entry_floor
        count = sum(
            1
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and value_floor <= order.limit_price < value_ceiling
            and order.submitted_at.astimezone(timezone).date() == target_date
            and (
                order.status in {"OPEN", "PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        )
        self._daily_value_entry_count_cache = (key, count)
        return count

    def _daily_realized_pnl(self, now: datetime) -> Decimal:
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        return sum(
            (
                trade.pnl
                for trade in self.closed_trades
                if trade.closed_at.astimezone(timezone).date() == target_date
            ),
            Decimal(0),
        )

    def _entered_markets_today(self, now: datetime) -> set[str]:
        # One `astimezone()` per order over the whole book: the profiler put
        # this among the top costs on a saturated core purely because the book
        # never shrinks. Memoised on the same order-book version counter as
        # `_reserved_for_orders`, plus the operator date it is asking about.
        #
        # Keyed on market_id alone (2026-11-23 review): each market is one
        # local day and its id is unique, so any filled entry still in the
        # book means "already traded". Filtering by the operator's calendar
        # day let a Tokyo market stopped out at 05:30Z be re-bought at 06:00Z
        # (midnight in Mexico City, still the same day in Tokyo).
        key = (self.orders.version,)
        cached = self._entered_markets_today_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        entered = {
            order.market_id
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and (
                order.status in {"PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        }
        self._entered_markets_today_cache = (key, entered)
        return entered

    def _prune_terminal_orders(self, now: datetime) -> int:
        """Drop old, resolved orders from memory -- the dict itself never

        did this on its own (see `_VersionedOrders`), and today's own
        first_mover/sealed-maker speed fix (300s TTL -> 30s) multiplies how
        many terminal orders pile up per hour by roughly 10x. Measured
        2026-09-12: ~23k -> ~40k orders within one session, cycle time
        ~100ms -> ~5s alongside it, because every read of this dict
        (`_reserved_for_orders`, `_entered_markets_today`, the daily counts,
        the preemption scan, and the checkpoint/API serialization that
        dominated the profiler) pays for the full size regardless of
        whether the old entries still matter to it.

        Only ever removes orders that are already FILLED/EXPIRED/CANCELLED
        (nothing still OPEN or PARTIAL is touched) and older than
        `paper_order_retention_hours`. Postgres already keeps the
        permanent, unabridged audit trail -- this only shrinks the live
        process's own working copy, which the daily counts above only ever
        need "today" of. Rate-limited by `paper_order_prune_seconds` so the
        sweep itself does not become a per-cycle cost.
        """

        if (
            self._orders_pruned_at is not None
            and (now - self._orders_pruned_at).total_seconds()
            < self._settings.paper_order_prune_seconds
        ):
            return 0
        self._orders_pruned_at = now
        cutoff = now - timedelta(hours=self._settings.paper_order_retention_hours)
        stale_ids = [
            order_id
            for order_id, order in self.orders.items()
            if order.status in {"FILLED", "EXPIRED", "CANCELLED"}
            and order.submitted_at < cutoff
        ]
        for order_id in stale_ids:
            del self.orders[order_id]
        return len(stale_ids)

    def _deploy_limit(self) -> Decimal:
        # Scale from current locked-in P&L, not the historical peak. A loss
        # therefore reduces subsequent exposure instead of leaving the bot at
        # a stale high-water risk level.
        return max(
            Decimal(0),
            self._settings.paper_deploy_limit
            + self.realized_pnl * self._settings.paper_profit_deploy_share,
        )

    def _bankroll_scale(self) -> Decimal:
        """How far current locked-in P&L has grown -- or shrunk -- the base
        sizing, as a multiplier: 1.0 at breakeven, >1 after realized profit,
        <1 (down to the floor) after a realized loss.

        Applied to every per-order, per-lane and per-city notional cap so
        position sizing genuinely tracks the bank in both directions.
        Before this, `_max_order_notional` grew only from
        `max(realized_pnl, 0)` -- a ratchet that floors at the base cap and
        never gives it back, so a bank that shrank from losses kept sizing
        as if nothing happened. Mirrors `_deploy_limit`, which already scales
        the *total* deployable capital the same way; this extends the same
        idea to how big any *one* ticket is allowed to be. Floored well
        above zero so a drawdown cannot compound into a bank too small to
        ever size a trade large enough to recover from it.
        """

        base = self._settings.paper_max_order_notional
        grown = base + self.realized_pnl * self._settings.paper_profit_order_share
        return max(self._settings.paper_bankroll_scale_floor, grown / base)

    def _max_order_notional(self) -> Decimal:
        """Grow or shrink each paper ticket with locked-in P&L."""

        return self._settings.paper_max_order_notional * self._bankroll_scale()

    def sizing_ladder_multiplier(self) -> Decimal:
        return self._settings.paper_sizing_ladder_multiplier ** self.sizing_level

    def _probabilistic_cap(self, signal: PaperSignal) -> Decimal:
        """Forecast-lane cap: base (grown with profit) x confidence tier x ladder."""

        cap = self._lane_max_order_notional(
            self._settings.paper_probabilistic_entry_max_order_notional
        )
        if signal.model_probability >= self._settings.paper_probabilistic_high_confidence_probability:
            cap *= self._settings.paper_probabilistic_high_confidence_multiplier
        return cap * self.sizing_ladder_multiplier()

    def _record_ladder_outcome(self, pnl: Decimal) -> None:
        if pnl > 0:
            self.sizing_consecutive_wins += 1
            if self.sizing_consecutive_wins >= self._settings.paper_sizing_ladder_step_wins:
                self.sizing_consecutive_wins = 0
                self.sizing_level = min(
                    self._settings.paper_sizing_ladder_max_level, self.sizing_level + 1
                )
        elif pnl < 0:
            self.sizing_consecutive_wins = 0
            self.sizing_level = max(0, self.sizing_level - 1)

    def _lane_max_order_notional(self, base: Decimal) -> Decimal:
        """Scale a per-lane order cap at the same rate `_max_order_notional`

        scales the general one -- see `_bankroll_scale`. Found 2026-09-11:
        the per-lane caps (sealed_maker, hold_to_resolution,
        monotonic_single_source, and first_mover_single_source when
        separately configured) were plain `Decimal` settings, so raising
        them on 2026-09-10 ("apostar más") was a one-time bump that then sat
        frozen while realized profit kept growing the *general* cap right
        past them -- these lanes carry the highest-confidence signals
        (sealed/monotonic reads) yet were the ones stuck unable to size up
        with the bankroll. Same scale factor, just anchored to the lane's
        own base instead of the general one.
        """

        return base * self._bankroll_scale()

    def _min_edge_reference(self, signal: PaperSignal) -> Decimal:
        """The minimum net edge THIS signal's own lane required to authorize
        it at all -- the "at the floor" reference point for edge-scaled
        sizing.

        `net_edge` is shared between the general gate and the probabilistic
        one (same `SignalInput`, same formula -- only their `min_edge`
        differs), and `signal.probabilistic_entry` only records that the
        probabilistic lane's *confirmation* criteria (probability, ask
        floor, exact-bucket window) were met, not which gate's edge check
        actually admitted the trade -- a signal can clear the probabilistic
        lane's confirmation yet still get admitted through the general
        gate's looser edge minimum. Using the smaller of the two applicable
        minimums as the reference avoids treating a trade that only needed
        to clear the general gate's edge as if it were scraping by against
        the probabilistic lane's stricter 0.05 floor.
        """

        general_reference = self._min_edge_for(signal.model_probability)
        if not signal.probabilistic_entry:
            return general_reference
        if signal.model_probability < self._settings.paper_min_probability:
            # Below the general gate's own probability floor -- `decision`
            # (the general/high-confidence gate) structurally could not have
            # admitted this trade (its own model_probability check would
            # refuse it), so only the probabilistic gate's edge minimum ever
            # applied. This is the common case: the probabilistic lane's own
            # target population (paper_probabilistic_entry_min_probability,
            # 0.80 default) sits well below paper_min_probability (0.94), so
            # `min(general_reference, ...)` below was dead code for it --
            # general_reference (0.005-0.025) is always smaller than 0.05,
            # so it was silently substituting the wrong, far looser
            # reference for essentially every real probabilistic-lane trade,
            # sizing them at the full cap almost regardless of their actual
            # edge -- exactly the risky lane this feature most needed to
            # scale down when the edge was merely adequate.
            return self._settings.paper_probabilistic_entry_min_net_edge
        # High enough to structurally clear both gates' probability floors --
        # genuinely ambiguous which one admitted it, so use the smaller (more
        # generous) of the two as before.
        return min(general_reference, self._settings.paper_probabilistic_entry_min_net_edge)

    def _edge_scaled_budget_fraction(self, signal: PaperSignal) -> Decimal:
        """Personalize order size to how good THIS bet's own edge is, not
        just which lane it came from -- 2026-09-07, explicit user request.
        Before this, every signal in a lane sized to that lane's flat cap
        regardless of whether its net edge barely cleared the lane's own
        minimum or cleared it several times over.

        Linear interpolation only: a signal right at its lane's own minimum
        required edge sizes at `paper_edge_scaled_sizing_floor` (0.40
        default) of the lane's cap; a signal at 2x that minimum edge or more
        sizes at the full cap. Never below the floor, never above 1.0.
        Falls back to the full cap (1.0) when the reference edge is 0 or
        negative to avoid a division by zero -- that lane's own gate has
        already established a real minimum in every ordinary case.
        """

        # Sealed-maker, hold-to-resolution and ANY first-mover tier (both
        # single_source and two_source, not only single_source despite the
        # narrower name of the settings/cap this mirrors) price against true
        # settlement or a corroboration race, not the generic
        # fair_price-minus-ask `net_edge` this scales -- their sizing already
        # has its own, purpose-built cap and economics. Scaling them by a
        # `net_edge` figure that does not represent what actually admitted
        # them would corrupt tuned behaviour, not personalize it. Only the
        # general and probabilistic lanes -- where `net_edge` genuinely is
        # the admitting criterion -- are scaled.
        if (
            signal.sealed_maker_entry
            or signal.hold_to_resolution_entry
            or signal.single_source_monotonic_entry
            or signal.first_mover_tier != "none"
        ):
            return Decimal("1.00")
        floor = self._settings.paper_edge_scaled_sizing_floor
        reference = self._min_edge_reference(signal)
        if reference <= 0:
            return Decimal("1.00")
        excess_over_minimum = (signal.net_edge - reference) / reference
        fraction = floor + (Decimal("1.00") - floor) * excess_over_minimum
        return max(floor, min(Decimal("1.00"), fraction))

    def _reserve(self) -> Decimal:
        return (
            self._settings.paper_reserve
            + max(self.realized_pnl, Decimal(0)) * self._settings.paper_profit_reserve_share
        )

    def _reserved_cost(self, order: PaperOrder) -> Decimal:
        price = max(order.limit_price, order.max_entry_price)
        return order.remaining_shares * (price + taker_fee_per_share(price, self._order_fee_rate(order)))

    def _station_day_headroom(self, signal: PaperSignal) -> Decimal:
        fraction = self._settings.paper_station_day_loss_fraction
        if not fraction:
            return self._deploy_limit()
        parser = TemperatureQuestionParser()
        exposures: list[TemperatureExposure] = []
        for position in self.positions.values():
            if position.target_date == signal.target_date and (
                (signal.station_id and position.station_id == signal.station_id)
                or position.city == signal.city
            ):
                exposures.append(TemperatureExposure(
                    parser.parse(position.title), position.outcome, position.shares, position.cost_basis
                ))
        for order in self.orders.values():
            if (
                order.status in {"OPEN", "PARTIAL"} and order.purpose == "ENTRY"
                and order.target_date == signal.target_date
                and ((signal.station_id and order.station_id == signal.station_id) or order.city == signal.city)
            ):
                exposures.append(TemperatureExposure(
                    parser.parse(order.title), order.outcome, order.remaining_shares,
                    self._reserved_cost(order), pending=True,
                ))
        bankroll = max(Decimal(0), self._settings.paper_bankroll + self.realized_pnl)
        return max(Decimal(0), bankroll * fraction - worst_temperature_loss(exposures))

    @staticmethod
    def _order_fee_rate(order: PaperOrder) -> Decimal:
        return order.taker_fee_rate if order.taker_fee_rate is not None else weather_taker_rate_at(order.submitted_at)

    def _exit_fee(
        self, position: PaperPosition, shares: Decimal, price: Decimal, now: datetime
    ) -> Decimal:
        if not self._settings.paper_charge_exit_taker_fee:
            return Decimal(0)
        rate = position.taker_fee_rate
        return shares * taker_fee_per_share(price, rate if rate is not None else weather_taker_rate_at(now))

    @staticmethod
    def _paper_spec_complete(spec: ResolutionSpec) -> bool:
        return bool(
            spec.station_id
            and (len(spec.station_id) == 4 or spec.station_id == HKO_STATION_ID)
            and spec.timezone
            and spec.local_date
            and spec.unit in {"C", "F"}
            and spec.rounding_method.value != "unknown"
        )

    def _min_edge_for(self, probability: Decimal) -> Decimal:
        """The `min_edge` `EntrySignalGate` will apply to this candidate.

        Mirrors the `gate = (...)` selection later in `cycle` -- kept as a
        single source so `_sealed_maker_ceiling` predicts the exact gate a
        signal will be judged against instead of a second, drifting copy.
        """

        return (
            self._settings.paper_high_confidence_min_net_edge
            if probability >= self._settings.paper_high_confidence_min_probability
            else self._settings.paper_min_edge
        )

    @staticmethod
    def _solve_price_below_cost_target(
        target: Decimal, fee_rate: Decimal = LEGACY_WEATHER_TAKER_RATE
    ) -> Decimal:
        """Highest `p` with `p + 0.05*p*(1-p) <= target` (the taker-fee curve).

        Solves the quadratic `0.05*p**2 - 1.05*p + target == 0` for its
        smaller root.
        """

        if fee_rate == 0:
            return min(max(target, Decimal(0)), Decimal("0.999"))
        a = fee_rate
        b = 1 + fee_rate
        discriminant = b * b - 4 * a * target
        if discriminant <= 0:
            return Decimal("0")
        price = (b - discriminant.sqrt()) / (2 * a)
        return min(max(price, Decimal("0")), Decimal("0.999"))

    def _sealed_maker_ceiling(
        self, probability: Decimal, min_edge: Decimal, fee_rate: Decimal = LEGACY_WEATHER_TAKER_RATE
    ) -> Decimal:
        """Highest sealed maker bid that still clears on both applicable gates.

        Computed live instead of the old flat 0.985 -- the point of making it
        dynamic is to let a bid climb past that constant and still win a
        queue whose resting best bid sits anywhere below true breakeven. Two
        independent constraints both have to hold, so the ceiling is the
        tighter of:
        (1) the round-trip against TRUE SETTLEMENT (not the 0.99 flip) stays
            above `paper_sealed_maker_min_net_edge` after the entry leg's
            taker fee. `reprice_and_exit`'s `immediate_bid_ready` already
            takes a 0.99 buyer opportunistically but otherwise holds a sealed
            position to real settlement at 1.00 (see `entered_on_seal`) --
            so 0.99 was never the actual floor this lane's economics should
            have been measured against, only a conservative stand-in for it.
            Settlement carries no CLOB taker fee (`_exit_fee_per_share(1)`
            evaluates to 0 by construction: `0.05*p*(1-p)` at p=1).
        (2) the model-probability net-edge gate this signal will actually be
            judged on (`EntrySignalGate`, `high_confidence` or plain
            depending on `probability`) still clears its own `min_edge`,
            after the same fixed adverse-selection/data-uncertainty
            penalties charged in `signal_input` below.
        Both reduce to the same `price + taker_fee(price) <= target` shape,
        so whichever `target` is smaller binds. Measured 2026-09-05: (2)
        dominates in practice regardless of how (1) is computed, because its
        fixed ~0.013 margin+cost haircut caps the ceiling near 0.986 even at
        probability=1 -- so this fix is a real correction (the round-trip
        floor is no longer artificially tighter than it should be) but not,
        by itself, what would let a bid compete with a resting 0.995-0.999.
        """

        settlement_value = Decimal(1)
        round_trip_target = (
            settlement_value
            - self._settings.paper_sealed_maker_min_net_edge
        )
        signal_gate_target = (
            probability
            - min_edge
            - self._SIGNAL_ADVERSE_SELECTION_PENALTY
            - self._SIGNAL_DATA_UNCERTAINTY_PENALTY
        )
        # A solved price that lands exactly on a gate's own boundary can come
        # back on the wrong side of it once the gate re-derives net_edge from
        # scratch (Decimal.sqrt() rounding vs. the gate's own arithmetic) --
        # so leave one tick of real headroom rather than a knife's edge.
        target = min(round_trip_target, signal_gate_target) - Decimal("0.0001")
        return self._solve_price_below_cost_target(target, fee_rate)

    def _maker_ceiling(
        self, sealed: bool, probability: Decimal, min_edge: Decimal,
        fee_rate: Decimal = LEGACY_WEATHER_TAKER_RATE,
    ) -> Decimal:
        """How high a resting bid may go.

        A sealed outcome is a physical fact, so what should cap the bid is
        the round-trip economics against the 0.99 exit and the entry gate's
        own net-edge requirement, computed live by `_sealed_maker_ceiling` --
        not a constant that sat one tick below where the opportunities are.
        """

        if sealed and self._settings.paper_sealed_maker_entry_enabled:
            return self._sealed_maker_ceiling(probability, min_edge, fee_rate)
        return self._settings.paper_reference_target_entry

    @staticmethod
    def _maker_limit(
        book: LocalOrderBook, tick_size: Decimal, ceiling: Decimal = Decimal("0.96")
    ) -> Decimal | None:
        """The price we would post, capped at `ceiling`.

        The cap used to be a hardcoded 0.96, one tick below where the reference
        trader is routinely filled. A sealed outcome passes the higher ceiling
        so the round-trip economics decide the price rather than a constant;
        every other caller keeps the old value.
        """

        # `ceiling` now comes from `_sealed_maker_ceiling`, which solves a
        # quadratic and so returns full Decimal precision (0.990951677...).
        # When it binds, that lands the limit between real tick levels: the
        # book has no such price, so `book.bids.get(limit)` in _entry_order
        # reads 0 queue-ahead and the fill model believes it is alone at the
        # front of a level that does not exist -- and a real CLOB would reject
        # the price outright. Snap down to the tick before comparing.
        ceiling = (
            (ceiling / tick_size).to_integral_value(rounding=ROUND_DOWN) * tick_size
            if tick_size > 0
            else ceiling
        )
        bid, ask = book.best_bid, book.best_ask
        if bid is None:
            return (
                min(ask - tick_size, ceiling)
                if ask is not None and ask > tick_size
                else None
            )
        if ask is None:
            return min(bid + tick_size, ceiling)
        return min(bid + tick_size, ask - tick_size, ceiling)

    @staticmethod
    def _id(*parts: str) -> str:
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]
