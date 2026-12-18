"""Share station evidence across outcomes, only for the current decision pass."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from weather_trader.market_data import LocalOrderBook
from weather_trader.paper import PaperCandidate, StationExtrema
from weather_trader.runtime_parts.forecasts import ForecastsLayer
from weather_trader.runtime_parts.universe import Contract
from weather_trader.weather import EnsembleExtremeForecast


@dataclass(frozen=True, slots=True)
class StationEvidence:
    extrema: StationExtrema
    primary: StationExtrema | None
    secondary: tuple[StationExtrema, ...]
    source_until: datetime
    forecast: EnsembleExtremeForecast | None
    history: tuple[tuple[date, Decimal, Decimal], ...]

    def candidate(
        self, item: Contract, side: Literal["No", "Yes"], book: LocalOrderBook
    ) -> PaperCandidate:
        return PaperCandidate(
            market=item.market,
            spec=item.spec,
            represented=item.represented,
            token_id=book.token_id,
            book=book,
            outcome=side,
            tick_size=book.tick_size,
            min_order_size=book.min_order_size,
            extrema=self.extrema,
            primary_extrema=self.primary,
            secondary_extrema=self.secondary,
            source_verified_until=self.source_until,
            forecast=self.forecast,
            recent_daily_extremes=self.history,
        )


class CandidatesLayer(ForecastsLayer):
    def _station_evidence(self, item: Contract) -> StationEvidence | None:
        spec = item.spec
        if not spec.station_id or not spec.timezone or spec.local_date is None:
            return None
        station, day = spec.station_id.upper(), spec.local_date
        extrema = self._extrema(
            station,
            spec.timezone,
            day,
            hourly_only=spec.hourly_data_only,
            routine_metar=spec.routine_metar_only,
        )
        if extrema is None:
            return None
        # AWC is the only feed labelling routine METAR. Scanning the rest of
        # the station cache would be wasted work and cannot corroborate it.
        secondary = (
            ()
            if spec.routine_metar_only
            else self._secondary_extrema_by_source(station, spec.timezone, day)
        )
        primary = self._contractual_extrema(spec, secondary)
        if spec.routine_metar_only and primary is not None:
            secondary = (primary,)
        return StationEvidence(
            extrema=extrema,
            primary=primary,
            secondary=secondary,
            source_until=self._source_valid_until(spec.resolution_source),
            forecast=self._candidate_forecast((station, day)),
            history=tuple(
                row for row in self._recent_extremes_cache.get(station, ()) if row[0] < day
            ),
        )

    def _prepare_candidates(self, active: list[Contract]) -> list[PaperCandidate]:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        evidence: dict[tuple[object, ...], StationEvidence | None] = {}
        candidates: list[PaperCandidate] = []
        stations: set[str] = set()
        prepared = 0
        for item in active:
            spec = item.spec
            key = (
                spec.station_id,
                spec.timezone,
                spec.local_date,
                spec.resolution_source,
                spec.hourly_data_only,
                spec.routine_metar_only,
            )
            if key not in evidence:
                evidence[key] = self._station_evidence(item)
            snapshot = evidence[key]
            if snapshot is None:
                continue
            prepared += 1
            stations.add(snapshot.extrema.station_id)
            no, yes = self._execution_pair(item.no_token, item.yes_token, now_ms)
            if (
                no is not None
                and item.no_token not in self._paper_candidates
                or yes is not None
                and item.yes_token not in self._paper_candidates
            ):
                # First valid quote after initial subscription or recovery.
                # Don't wait for another price change to evaluate a quiet book.
                self._paper_pending_entry_station_ids.add(snapshot.extrema.station_id.upper())
            if no is not None:
                candidates.append(snapshot.candidate(item, "No", no))
            if yes is not None:
                candidates.append(snapshot.candidate(item, "Yes", yes))
        self._paper_prepared_market_count = prepared
        self._paper_weather_station_count = self._paper_station_count = len(stations)
        return candidates
