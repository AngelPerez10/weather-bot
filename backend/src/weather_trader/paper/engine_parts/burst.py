"""Passive learning of when a 99c buyer shows up."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from decimal import Decimal

from weather_trader.market_data import MarketTrade
from weather_trader.paper.engine_parts.forecast_gates import ForecastGatesLayer
from weather_trader.paper.engine_parts.types import (
    PaperCandidate,
    _BurstBookObservation,
    _PassiveBurstFeatures,
)
from weather_trader.signals.temperature_market import (
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)


class BurstLayer(ForecastGatesLayer):
    """Passive learning of when a 99c buyer shows up."""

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
        # This runs on every book update over every tracked token (~2,600), so
        # the common path must stay O(1) per token: search for the expiry
        # boundary only when the oldest entry really expired, and compare
        # movements only for siblings (same event) of the updated tokens, the
        # only ones the features below can see. Doing both for every token was
        # 38% of the process's CPU (2026-12-18). Histories are appended in
        # time order, so expiry is a prefix drop.
        events = {candidate.market.event_id for candidate in candidates}
        moving_tokens_by_event: dict[str, set[str]] = {}
        for token_id, history in list(self._burst_book_history.items()):
            if not history or history[-1].observed_at < cutoff:
                self._burst_book_history.pop(token_id, None)
                continue
            if history[0].observed_at < cutoff or len(history) > 200:
                expired = bisect_left(history, cutoff, key=lambda item: item.observed_at)
                history = history[max(expired, len(history) - 200) :]
                self._burst_book_history[token_id] = history
            latest = history[-1]
            if latest.event_id not in events:
                continue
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
            queue_reference = self._observation_at_or_before(history, recent_start)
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
