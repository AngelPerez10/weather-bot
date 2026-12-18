"""Vetoes that only apply to the forecast lane."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from weather_trader.paper.engine_parts.state import EngineState
from weather_trader.paper.engine_parts.types import PaperCandidate, StationExtrema
from weather_trader.signals.temperature_market import celsius_to_unit
from weather_trader.weather.metar_settlement import round_half_up


class ForecastGatesLayer(EngineState):
    """Vetoes that only apply to the forecast lane."""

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
