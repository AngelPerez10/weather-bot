"""Race log: how much was still for sale when a report decided a bin.

The reference wallet's 248 November round trips (0 losses) all share one shape:
a METAR shows the day's extreme already past a bin, so that bin's "No" is
decided, and it buys whatever is still offered below ~0.97 and sells at 0.99
seconds later. Whether that edge exists FOR US depends only on what the book
looks like the instant our first copy of the deciding report arrives.

``RaceLog.observe`` is called after every weather ingest. For each market of a
station whose outcome just became decided by the station's own extreme, it
writes one JSON line with the winning token's book at that instant: best bid,
best ask, and the shares/dollars offered at or below 0.97 and 0.985. Nothing
here trades; it only measures (2026-11-24, user's "point 1").
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from weather_trader.signals.temperature_market import (
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)

_PRICE_LEVELS = (Decimal("0.97"), Decimal("0.985"))
# A report this old when first seen is a restart backfill, not a race.
_MAX_REPORT_AGE_SECONDS = 900


@dataclass(frozen=True)
class RaceMarket:
    market_id: str
    question: str
    station_id: str
    represented: Any
    yes_token_id: str
    no_token_id: str
    routine_metar_only: bool


class RaceLog:
    def __init__(self, path: Path, *, correction_buffer: Decimal) -> None:
        self.path = path
        self._buffer = correction_buffer
        self._seen: set[tuple[str, str]] = set()
        self.recorded = 0
        self.with_ask_at_097 = 0

    def observe(
        self,
        now: datetime,
        markets: Iterable[RaceMarket],
        extrema_for: Callable[[RaceMarket], Any],
        contract_extrema_for: Callable[[RaceMarket], Any],
        book_for: Callable[[str], Any],
    ) -> int:
        lines: list[str] = []
        for market in markets:
            extrema = extrema_for(market)
            if extrema is None:
                continue
            impossible = yes_is_monotonically_impossible(
                market.represented,
                observed_maximum_celsius=extrema.maximum_celsius,
                observed_minimum_celsius=extrema.minimum_celsius,
                correction_buffer=self._buffer,
            )
            certain = yes_is_monotonically_certain(
                market.represented,
                observed_maximum_celsius=extrema.maximum_celsius,
                observed_minimum_celsius=extrema.minimum_celsius,
                correction_buffer=self._buffer,
            )
            if not (impossible or certain):
                continue
            side = "No" if impossible else "Yes"
            key = (market.market_id, side)
            if key in self._seen:
                continue
            self._seen.add(key)
            observed_at = extrema.latest_observed_at
            age = (now - observed_at).total_seconds() if observed_at else None
            if age is None or age > _MAX_REPORT_AGE_SECONDS:
                continue  # decided long before we could have raced it
            contract = contract_extrema_for(market)
            contract_decided = bool(
                contract is not None
                and (
                    yes_is_monotonically_impossible(
                        market.represented,
                        observed_maximum_celsius=contract.maximum_celsius,
                        observed_minimum_celsius=contract.minimum_celsius,
                        correction_buffer=self._buffer,
                    )
                    if impossible
                    else yes_is_monotonically_certain(
                        market.represented,
                        observed_maximum_celsius=contract.maximum_celsius,
                        observed_minimum_celsius=contract.minimum_celsius,
                        correction_buffer=self._buffer,
                    )
                )
            )
            token = market.no_token_id if impossible else market.yes_token_id
            book = book_for(token)
            row: dict[str, object] = {
                "at": now.isoformat(),
                "market_id": market.market_id,
                "question": market.question,
                "station_id": market.station_id,
                "side": side,
                "observed_at": observed_at.isoformat() if observed_at else None,
                "seen_after_observation_s": round(age, 1),
                "source": extrema.latest_source,
                "routine_metar_only": market.routine_metar_only,
                "contract_decided": contract_decided,
                "best_bid": None,
                "best_ask": None,
                "book_age_s": None,
            }
            if book is not None:
                row["best_bid"] = str(book.best_bid) if book.best_bid is not None else None
                row["best_ask"] = str(book.best_ask) if book.best_ask is not None else None
                stamp = book.received_at_ms or book.timestamp_ms
                if stamp:
                    row["book_age_s"] = round(
                        now.timestamp() - stamp / 1000, 1
                    )
                for level in _PRICE_LEVELS:
                    offered = [
                        (price, size) for price, size in book.asks.items() if price <= level
                    ]
                    row[f"ask_shares_le_{level}"] = str(sum(size for _, size in offered))
                    row[f"ask_dollars_le_{level}"] = str(
                        sum(price * size for price, size in offered).quantize(Decimal("0.01"))
                    )
                if any(price <= _PRICE_LEVELS[0] for price in book.asks):
                    self.with_ask_at_097 += 1
            lines.append(json.dumps(row, ensure_ascii=False))
        if lines:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            self.recorded += len(lines)
        return len(lines)
