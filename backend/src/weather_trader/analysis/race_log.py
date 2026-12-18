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

from weather_trader.market_data.order_book import LocalOrderBook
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
    def __init__(
        self, path: Path, *, correction_buffer: Decimal, max_book_age_seconds: float = 4
    ) -> None:
        self.path = path
        self._buffer = correction_buffer
        self._max_book_age_seconds = max_book_age_seconds
        self._seen: set[tuple[str, str]] = set()
        self._pending: dict[str, tuple[datetime, dict[str, object]]] = {}
        self.recorded = 0
        self.with_fresh_book = 0
        self.delayed_books = 0
        self.with_ask_at_097 = 0

    def observe(
        self,
        now: datetime,
        markets: Iterable[RaceMarket],
        extrema_for: Callable[[RaceMarket], Any],
        contract_extrema_for: Callable[[RaceMarket], Any],
        book_for: Callable[[str], LocalOrderBook | None],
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
            if age is None or not 0 <= age <= _MAX_REPORT_AGE_SECONDS:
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
                "sample": "report",
                "market_id": market.market_id,
                "question": market.question,
                "station_id": market.station_id,
                "side": side,
                "observed_at": observed_at.isoformat() if observed_at else None,
                "seen_after_observation_s": round(age, 1),
                "source": extrema.latest_source,
                "routine_metar_only": market.routine_metar_only,
                "contract_decided": contract_decided,
            }
            quote = self._quote(book, now)
            if quote["book_status"] == "fresh":
                self.with_fresh_book += 1
                if book is not None and any(price <= _PRICE_LEVELS[0] for price in book.asks):
                    self.with_ask_at_097 += 1
            else:
                self._pending[token] = (now, row)
            lines.append(json.dumps({**row, **quote}, ensure_ascii=False))
        self._append(lines)
        self.recorded += len(lines)
        return len(lines)

    def _quote(self, book: LocalOrderBook | None, now: datetime) -> dict[str, object]:
        quote: dict[str, object] = {
            "book_status": "missing", "best_bid": None, "best_ask": None, "book_age_s": None,
        }
        if book is None:
            return quote
        if not book.synchronized:
            quote["book_status"] = "desynchronized"
            return quote
        stamp = book.validated_at_ms or book.received_at_ms or book.timestamp_ms
        age = now.timestamp() - stamp / 1000 if stamp is not None else None
        quote["book_age_s"] = round(age, 3) if age is not None else None
        if age is None or not 0 <= age <= self._max_book_age_seconds:
            quote["book_status"] = "stale"
            return quote
        quote["book_status"] = "fresh"
        quote["best_bid"] = str(book.best_bid) if book.best_bid is not None else None
        quote["best_ask"] = str(book.best_ask) if book.best_ask is not None else None
        for level in _PRICE_LEVELS:
            offered = [(price, size) for price, size in book.asks.items() if price <= level]
            quote[f"ask_shares_le_{level}"] = str(sum(size for _, size in offered))
            dollars = sum((price * size for price, size in offered), Decimal(0))
            quote[f"ask_dollars_le_{level}"] = str(dollars.quantize(Decimal("0.01")))
        return quote

    def observe_pending_books(self, now: datetime, books: dict[str, LocalOrderBook]) -> None:
        """Record the first usable quote separately. Never backdate or count it as immediate."""
        lines: list[str] = []
        for token, (reported, row) in list(self._pending.items()):
            delay = (now - reported).total_seconds()
            if delay > _MAX_REPORT_AGE_SECONDS:
                del self._pending[token]
                continue
            if delay < 0 or token not in books:
                continue
            quote = self._quote(books[token], now)
            if quote["book_status"] != "fresh":
                continue
            sample = {
                **row, **quote, "sample": "delayed_book", "at": now.isoformat(),
                "report_at": reported.isoformat(), "book_delay_s": round(delay, 3),
            }
            lines.append(json.dumps(sample, ensure_ascii=False))
            del self._pending[token]
        self._append(lines)
        self.delayed_books += len(lines)

    def _append(self, lines: list[str]) -> None:
        if lines:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
