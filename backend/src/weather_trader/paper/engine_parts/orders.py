"""Entry orders: creation, revalidation and simulated fills."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Literal

from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.market_data.fees import taker_fee_per_share, weather_taker_rate_at
from weather_trader.paper.engine_parts.evidence import EvidenceLayer
from weather_trader.paper.engine_parts.sizing import SizingLayer
from weather_trader.paper.engine_parts.types import PaperCandidate
from weather_trader.paper.models import PaperOrder, PaperPosition, PaperSignal


class OrdersLayer(EvidenceLayer, SizingLayer):
    """Entry orders: creation, revalidation and simulated fills."""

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

    def _entry_order(
        self,
        candidate: PaperCandidate,
        signal: PaperSignal,
        now: datetime,
        *,
        reference_score: Decimal = Decimal(-999),
    ) -> PaperOrder | None:
        """Compatibility wrapper for simulations that only consume created orders."""
        result = self._entry_plan(candidate, signal, now, reference_score=reference_score)
        return result if isinstance(result, PaperOrder) else None

    def _below_minimum(
        self, signal: PaperSignal, now: datetime, budget: Decimal, minimum: Decimal
    ) -> PaperSignal:
        reason = "entry_budget_below_minimum"
        if self._settings.paper_limit_open_daily_risk:
            risk = self.risk_snapshot(now)
            if risk.remaining <= 0:
                reason = "daily_risk_committed"
            elif risk.remaining < minimum:
                reason = "daily_risk_below_minimum"
            elif risk.per_order_limit is not None and risk.per_order_limit < minimum:
                reason = "order_risk_below_minimum"
        return signal.reject_entry(reason, budget=budget, minimum=minimum)

    def _entry_plan(
        self,
        candidate: PaperCandidate,
        signal: PaperSignal,
        now: datetime,
        *,
        reference_score: Decimal = Decimal(-999),
    ) -> PaperOrder | PaperSignal:
        """Size and price once, returning an order or an explicit refusal."""
        if not signal.allowed:
            return signal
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
                return signal.reject_entry("forecast_entry_cooldown")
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
            return signal.reject_entry("entry_limit_unavailable")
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
            self._entry_headroom(now),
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
            if (
                shares < candidate.min_order_size
                or shares * entry_all_in_price + Decimal("0.01") < applicable_min_notional
            ):
                minimum = max(applicable_min_notional, candidate.min_order_size * entry_all_in_price)
                if budget < minimum:
                    return self._below_minimum(signal, now, budget, minimum)
                return signal.reject_entry(
                    "entry_depth_below_minimum", budget=budget, minimum=minimum
                )
            # A verified 0.99 exit turns this into a short-lived taker entry.
            limit = ask
        else:
            if self._settings.paper_require_fast_exit_liquidity:
                return signal.reject_entry("fast_exit_liquidity_required")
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
                minimum = max(minimum_notional, candidate.min_order_size * maximum_all_in_price)
                return self._below_minimum(signal, now, budget, minimum)
        if limit < style_floor:
            return signal.reject_entry("entry_limit_below_floor")
        if not immediate_entry and ask is not None and limit >= ask:
            return signal.reject_entry("entry_limit_crosses_ask")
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
            contract_fingerprint=candidate.contract_fingerprint(),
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
            if (
                current_candidate is not None
                and order.contract_fingerprint is not None
                and current_candidate.contract_fingerprint() != order.contract_fingerprint
            ):
                self.orders[order_id] = order.model_copy(update={
                    "status": "CANCELLED", "cancel_reason": "contract_changed",
                })
                continue
            if current_candidate is not None and current_candidate.source_unverified(now):
                self.orders[order_id] = order.model_copy(update={
                    "status": "CANCELLED", "cancel_reason": "primary_source_unverified",
                })
                continue
            if current_candidate is not None:
                rate = current_candidate.market.taker_fee_rate
                if rate is None:
                    rate = weather_taker_rate_at(now)
                if order.taker_fee_rate != rate:
                    order = order.model_copy(update={"taker_fee_rate": rate})
            if self._settings.paper_limit_open_daily_risk:
                # The pending order is already reserved. Only charge a change
                # in its fee and never double-count an actual partial fill.
                risk = self.risk_snapshot(now)
                reserved = self._reserved_cost(order)
                position = self.positions.get(order.market_id)
                spent = position.cost_basis if position else Decimal(0)
                if risk.per_order_limit is not None and spent + reserved > risk.per_order_limit:
                    self.orders[order_id] = order.model_copy(update={
                        "status": "CANCELLED", "cancel_reason": "order_risk_limit",
                    })
                    continue
                delta = reserved - self._reserved_cost(self.orders[order_id])
                if (risk.open_cost + risk.reserved_buys + delta
                        > risk.daily_limit + min(Decimal(0), risk.realized_today)):
                    self.orders[order_id] = order.model_copy(update={
                        "status": "CANCELLED", "cancel_reason": "daily_risk_committed",
                    })
                    continue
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
