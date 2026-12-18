"""Turns one candidate into an authorised or rejected signal."""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from weather_trader.market_data.fees import taker_fee_per_share, weather_taker_rate_at
from weather_trader.paper.engine_parts.burst import BurstLayer
from weather_trader.paper.engine_parts.orders import OrdersLayer
from weather_trader.paper.engine_parts.types import PaperCandidate, _PassiveBurstFeatures
from weather_trader.paper.models import PaperSignal
from weather_trader.signals.gate import SignalInput
from weather_trader.signals.temperature_market import (
    celsius_to_unit,
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)

logger = logging.getLogger("weather_trader.paper.engine")


class SignalsLayer(OrdersLayer, BurstLayer):
    """Turns one candidate into an authorised or rejected signal."""

    def _signal(
        self,
        candidate: PaperCandidate,
        now: datetime,
        forced_reasons: tuple[str, ...] = (),
        *,
        preview_entry: bool = True,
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
            entry_price=(candidate.book.best_ask or Decimal(1)),
            context_key=burst_features.context_key,
        )
        quick_exit_horizons = self.analytics.passive_exit_horizon_estimates(
            city=candidate.spec.city or "Unknown",
            station_id=station_id,
            entry_price=(candidate.book.best_ask or Decimal(1)),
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
        risk = self.risk_snapshot(now) if self._settings.paper_limit_open_daily_risk else None
        ticket = self._max_order_notional()
        if risk is not None:
            ticket = min(ticket, risk.remaining, risk.per_order_limit or risk.daily_limit)
        estimated_entry_shares = max(
            candidate.min_order_size,
            (
                ticket / ask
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
        realized_today = risk.realized_today if risk is not None else self._daily_realized_pnl(now)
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
            daily_loss_limit_reached=realized_today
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
        if candidate.source_unverified(now):
            forced_reasons = (*forced_reasons, "primary_source_unverified")
        if risk is not None and risk.remaining <= 0:
            forced_reasons = (*forced_reasons, "daily_risk_committed")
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
        signal = PaperSignal(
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
        # A direct preview must respect the same lot, price, fee and risk
        # constraints as execution. Batches plan once, in score order, after
        # reserving capital for higher-ranked candidates.
        if preview_entry and signal.allowed and risk is not None:
            plan = self._entry_plan(candidate, signal, now)
            if isinstance(plan, PaperSignal):
                return plan
        return signal
