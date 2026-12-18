from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.paper.engine_parts.exits import ExitsLayer
from weather_trader.paper.engine_parts.signals import SignalsLayer
from weather_trader.paper.engine_parts.types import (
    PaperCandidate,
    StationExtrema,
    _BurstBookObservation,
    _VersionedOrders,
)
from weather_trader.paper.models import PaperClosedTrade, PaperOrder, PaperPosition, PaperSignal

__all__ = ["PaperCandidate", "PaperTradingEngine", "StationExtrema", "_BurstBookObservation"]


class PaperTradingEngine(SignalsLayer, ExitsLayer):
    """Stateful, deterministic paper/shadow portfolio. It cannot submit exchange orders."""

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
        self._daily_pnl_cache = None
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
        ranked: list[tuple[Decimal, str, PaperCandidate, int]] = []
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
            signal = self._signal(candidate, decision_time, preview_entry=False)
            if signal.allowed and candidate.market.market_id in existing_markets:
                signal = signal.reject_entry("market_already_entered")
            self.signals.append(signal)
            if signal.allowed:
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
                    - min(signal.quick_exit_expected_seconds, Decimal(900)) / Decimal(9000)
                    + signal.local_time_priority
                    + lane_bonus
                    + volume_score
                    + (Decimal("0.20") if signal.first_mover_observation else Decimal(0))
                )
                ranked.append((reference_score, lane, candidate, len(self.signals) - 1))

        def portfolio_block(market_id: str, lane: str) -> str | None:
            # Re-test after each reservation, including the opposite side
            # of a market that just won a slot in this same batch.
            settings = self._settings
            if market_id in existing_markets:
                return "market_already_entered"
            if 0 < settings.paper_max_open_markets <= len(active_markets):
                return "open_market_limit"
            if 0 < settings.paper_daily_entry_limit <= daily_entries:
                return "daily_entry_limit"
            if lane == "value":
                if 0 < settings.paper_max_value_open_markets <= value_open_markets:
                    return "value_open_market_limit"
                if 0 < settings.paper_daily_value_entry_limit <= daily_value_entries:
                    return "daily_value_entry_limit"
            if lane == "anomaly" and 0 < settings.paper_max_anomaly_open_markets <= anomaly_open_markets:
                return "anomaly_open_market_limit"
            return None

        for reference_score, lane, candidate, index in sorted(
            ranked, key=lambda item: item[0], reverse=True
        ):
            signal = self.signals[index]
            reason = portfolio_block(candidate.market.market_id, lane)
            if reason:
                self.signals[index] = signal.reject_entry(reason)
                continue
            available = self._entry_headroom(decision_time)
            if available < Decimal(1) and self._settings.paper_capital_preemption_enabled:
                self._preempt_for_better_signal(reference_score, decision_time)
                available = self._entry_headroom(decision_time)
            plan = self._entry_plan(candidate, signal, decision_time, reference_score=reference_score)
            if isinstance(plan, PaperSignal):
                self.signals[index] = plan
                continue
            if available < Decimal(1):
                self.signals[index] = self._below_minimum(
                    signal, decision_time, available, Decimal(1)
                )
                continue
            self.orders[plan.order_id] = plan
            new_order_ids.add(plan.order_id)
            existing_markets.add(plan.market_id)
            active_markets.add(plan.market_id)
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
