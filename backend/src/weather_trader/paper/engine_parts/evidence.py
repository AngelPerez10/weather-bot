"""What the station and the contract say about an outcome."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weather_trader.domain.models import HKO_STATION_ID, ResolutionSpec
from weather_trader.paper.engine_parts.forecast_gates import ForecastGatesLayer
from weather_trader.paper.engine_parts.types import PaperCandidate, StationExtrema
from weather_trader.paper.models import PaperOrder
from weather_trader.signals.temperature_market import (
    _effective_buffer,
    celsius_to_unit,
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)


class EvidenceLayer(ForecastGatesLayer):
    """What the station and the contract say about an outcome."""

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
            not candidate.source_unverified(now)
            and not spec.resolution_basis_conflict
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
