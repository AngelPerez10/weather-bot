"""Direct quotes when the first contractual observation crosses a temperature boundary."""

from __future__ import annotations

import json
from collections import Counter, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from weather_trader.domain.models import Observation
from weather_trader.market_data.order_book import LocalOrderBook
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)

_PRICE_LEVELS = (Decimal("0.97"), Decimal("0.985"))
_MAX_REPORT_AGE_SECONDS = 900
type Side = Literal["No", "Yes"]


@dataclass(frozen=True, slots=True)
class RaceMarket:
    market_id: str
    question: str
    station_id: str
    represented: QuestionTemperatureRange
    yes_token_id: str
    no_token_id: str
    routine_metar_only: bool


@dataclass(frozen=True, slots=True)
class Crossing:
    market: RaceMarket
    side: Side
    observed_at: datetime
    received_at: datetime
    sampled_at: datetime
    source: str
    provider_received_at: datetime | None = None

    @property
    def token(self) -> str:
        return self.market.no_token_id if self.side == "No" else self.market.yes_token_id


class RaceLog:
    def __init__(
        self, path: Path, *, correction_buffer: Decimal, max_book_age_seconds: float = 4,
        started_at: datetime | None = None, defer_writes: bool = False,
    ) -> None:
        self.path = path
        self._buffer = correction_buffer
        self._max_book_age_seconds = max_book_age_seconds
        self._started_at = started_at
        self._defer_writes = defer_writes
        self._outbox: deque[str] = deque()
        self._seen: set[tuple[str, str]] = set()
        self._preliminary: set[tuple[str, str]] = set()
        self._historical: set[str] = set()
        self._pending: dict[str, tuple[datetime, dict[str, object]]] = {}
        self.recent: deque[dict[str, object]] = deque(maxlen=50)
        self.reasons: Counter[str] = Counter()
        self.recorded = 0
        self.with_fresh_book = 0
        self.delayed_books = 0
        self.with_ask_at_097 = 0
        self.historical = 0
        self.write_error: str | None = None

    def retain_markets(self, active: set[str]) -> None:
        self._historical.intersection_update(active)
        self._seen = {key for key in self._seen if key[0] in active}
        self._preliminary = {key for key in self._preliminary if key[0] in active}

    def _side(self, market: RaceMarket, maximum: Decimal, minimum: Decimal) -> Side | None:
        if yes_is_monotonically_impossible(
            market.represented, observed_maximum_celsius=maximum,
            observed_minimum_celsius=minimum, correction_buffer=self._buffer,
        ):
            return "No"
        if yes_is_monotonically_certain(
            market.represented, observed_maximum_celsius=maximum,
            observed_minimum_celsius=minimum, correction_buffer=self._buffer,
        ):
            return "Yes"
        return None

    def first_crossing(
        self, market: RaceMarket, rows: Sequence[Observation],
        arrivals: set[datetime], now: datetime,
    ) -> Crossing | None:
        """Rows are contractual, local-day filtered and oldest observation first.

        A monotonic boundary is crossed by one row. A newer row on the same
        side is not a new opportunity, even after a restart or late listing.
        """
        mid = market.market_id
        if mid in self._historical or (mid, "No") in self._seen or (mid, "Yes") in self._seen:
            return None
        for report in rows:
            if report.station_id.upper() != market.station_id.upper():
                continue
            value = report.temperature_celsius
            side = self._side(market, value, value)
            if side is None:
                continue
            observed = report.observed_at
            received = report.source_first_received_at or report.received_at
            if observed > now or received > now:
                continue
            if (observed not in arrivals or (now - observed).total_seconds() > _MAX_REPORT_AGE_SECONDS
                    or (self._started_at is not None and
                        (observed < self._started_at or received < self._started_at))):
                self._historical.add(mid)
                self.historical += 1
                return None
            return Crossing(
                market, side, observed, received, now, report.source, report.provider_received_at
            )
        return None

    def observe(
        self, now: datetime, markets: Iterable[RaceMarket],
        extrema_for: Callable[[RaceMarket], Any],
        contract_extrema_for: Callable[[RaceMarket], Any],
        book_for: Callable[[str], LocalOrderBook | None],
    ) -> int:
        """Replay legacy aggregate samples. A preliminary never consumes a confirmation."""
        recorded = 0
        for market in markets:
            extrema = extrema_for(market)
            if extrema is None or not extrema.latest_observed_at:
                continue
            side = self._side(market, extrema.maximum_celsius, extrema.minimum_celsius)
            if side is None:
                continue
            contract = contract_extrema_for(market)
            confirmed = contract is not None and self._side(
                market, contract.maximum_celsius, contract.minimum_celsius
            ) == side
            row = contract if confirmed else extrema
            cross = Crossing(
                market, side, row.latest_observed_at, getattr(row, "latest_received_at", now),
                now, row.latest_source,
            )
            recorded += int(self.record(cross, book_for(cross.token), confirmed=confirmed))
        return recorded

    def record(
        self, cross: Crossing, book: LocalOrderBook | None, *, confirmed: bool = True
    ) -> bool:
        market, now = cross.market, cross.sampled_at
        key = (market.market_id, cross.side)
        if key in self._seen or (not confirmed and key in self._preliminary):
            return False
        age = (now - cross.observed_at).total_seconds()
        if not 0 <= age <= _MAX_REPORT_AGE_SECONDS or cross.received_at > now:
            return False
        if book is not None and book.token_id != cross.token:
            book = None
        quote = self._quote(book, now)
        row: dict[str, object] = {
            "version": 2, "at": now.isoformat(), "sample": "report",
            "market_id": market.market_id, "question": market.question,
            "station_id": market.station_id, "side": cross.side,
            "observed_at": cross.observed_at.isoformat(),
            "provider_received_at": (
                cross.provider_received_at.isoformat() if cross.provider_received_at else None
            ),
            "received_at": cross.received_at.isoformat(),
            "seen_after_observation_s": round(age, 3),
            "capture_delay_ms": round((now - cross.received_at).total_seconds() * 1000, 2),
            "source": cross.source, "routine_metar_only": market.routine_metar_only,
            "contract_decided": confirmed,
        }
        reason = str(quote["book_status"])
        if reason == "fresh" and book is not None:
            ask = book.best_ask
            if ask is None:
                reason = "no_ask"
            elif ask > _PRICE_LEVELS[1]:
                reason = "ask_above_0985"
            elif book.ask_depth_at_or_below(_PRICE_LEVELS[1]) < book.min_order_size:
                reason = "below_lot"
            else:
                reason = "visible_depth"
        sample = {**row, **quote, "liquidity": reason}
        self._append([json.dumps(sample, ensure_ascii=False)])
        (self._seen if confirmed else self._preliminary).add(key)
        self._pending.pop(cross.token, None)
        if quote["book_status"] == "fresh" and book is not None:
            self.with_fresh_book += 1
            if any(price <= _PRICE_LEVELS[0] for price in book.asks):
                self.with_ask_at_097 += 1
        else:
            self._pending[cross.token] = (now, row)
        self.recorded += 1
        self.reasons[reason] += 1
        self.recent.appendleft(sample)
        return True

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
        if not lines:
            return
        if self._defer_writes:
            if len(self._outbox) + len(lines) > 8192:
                self.write_error = "race_log_backlog"
                raise OSError("Race log writer backlog")
            self._outbox.extend(lines)
        else:
            self._write(lines)

    async def flush(self) -> None:
        if self._outbox:
            import asyncio

            lines = list(self._outbox)
            try:
                await asyncio.to_thread(self._write, lines)
            except OSError as exc:
                self.write_error = type(exc).__name__
                return
            for _ in lines:
                self._outbox.popleft()
            self.write_error = None

    def _write(self, lines: list[str]) -> None:
        if lines:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
