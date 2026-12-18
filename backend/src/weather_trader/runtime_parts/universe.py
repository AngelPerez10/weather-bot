"""Read-only indexes for one Gamma snapshot. No prices or weather are cached here."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from weather_trader.api.store import ReadModel
from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
)


@dataclass(frozen=True, slots=True)
class Contract:
    market: DiscoveredMarket
    spec: ResolutionSpec
    represented: QuestionTemperatureRange
    no_token: str
    yes_token: str


type StationDay = tuple[str, str, date]


class MarketIndex:
    def __init__(self, model: ReadModel, parser: TemperatureQuestionParser) -> None:
        self.markets = model.markets
        self.specs = model.specs
        self.pairs: dict[str, tuple[str, str]] = {}
        self.by_station: dict[str, list[Contract]] = defaultdict(list)
        self.by_day: dict[StationDay, list[Contract]] = defaultdict(list)
        self._counts: dict[tuple[str, date], int] = defaultdict(int)
        self._by_token: dict[str, Contract] = {}
        self.token_order: dict[str, int] = {}
        usage = Counter(
            outcome.token_id for market in model.markets.values() for outcome in market.outcomes
        )
        self.duplicate_tokens = frozenset(token for token, count in usage.items() if count > 1)
        for market in model.markets.values():
            spec = model.specs.get(market.market_id)
            if spec and spec.local_date and spec.timezone:
                self._counts[(spec.timezone, spec.local_date)] += 1
            tokens = {item.label.casefold(): item.token_id for item in market.outcomes}
            no, yes = tokens.get("no"), tokens.get("yes")
            if not no or not yes or no == yes or len(market.outcomes) != 2:
                continue
            if no in self.duplicate_tokens or yes in self.duplicate_tokens:
                continue
            self.pairs[no] = self.pairs[yes] = (no, yes)
            if not spec or not spec.station_id or not spec.local_date or not spec.timezone:
                continue
            represented = parser.parse(market.question)
            if not represented:
                continue
            station = spec.station_id.upper()
            contract = Contract(market, spec, represented, no, yes)
            self.by_station[station].append(contract)
            self.by_day[(station, spec.timezone, spec.local_date)].append(contract)
            self._by_token[no] = self._by_token[yes] = contract
            self.token_order[no] = len(self.token_order)
            self.token_order[yes] = len(self.token_order)

    def for_token(self, token_id: str) -> Contract | None:
        return self._by_token.get(token_id)

    def subscription_order(self, token_id: str) -> tuple[datetime, str, str]:
        """Adjacent outcomes and closing windows minimize changes at rollover."""
        contract = self._by_token.get(token_id)
        end = contract.spec.observation_window_end if contract else None
        if end is None or end.tzinfo is None:
            end = datetime.max.replace(tzinfo=UTC)
        return end, contract.no_token if contract else token_id, token_id

    def today(self, now: datetime) -> tuple[int, list[Contract]]:
        active: set[tuple[str, date]] = set()
        count = 0
        for (timezone, day), size in self._counts.items():
            try:
                local_date = now.astimezone(ZoneInfo(timezone)).date()
            except (KeyError, ValueError):
                continue
            if local_date == day:
                active.add((timezone, day))
                count += size
        todays = [
            contract
            for (_, timezone, day), contracts in self.by_day.items()
            if (timezone, day) in active
            for contract in contracts
        ]
        # Preserve the original Gamma order for otherwise tied signals.
        todays.sort(key=lambda item: self.token_order[item.no_token])
        return count, todays
