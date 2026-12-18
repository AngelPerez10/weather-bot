"""Incremental complete-set projections kept separate from raw CLOB books."""

from __future__ import annotations

from dataclasses import dataclass

from .order_book import LocalOrderBook, merge_complementary_liquidity


@dataclass(slots=True)
class _Projection:
    no_raw: LocalOrderBook
    yes_raw: LocalOrderBook
    no: LocalOrderBook
    yes: LocalOrderBook


class BookProjections:
    """Cache only the expensive mirroring. Return independent mutable copies."""

    def __init__(self) -> None:
        self._cache: dict[str, _Projection] = {}
        self.hits = 0
        self.misses = 0

    def retain(self, wanted: set[str]) -> None:
        for token in self._cache.keys() - wanted:
            del self._cache[token]

    def executable(
        self,
        no: LocalOrderBook | None,
        yes: LocalOrderBook | None,
        now_ms: int,
        max_age_ms: float,
    ) -> tuple[LocalOrderBook | None, LocalOrderBook | None]:
        """Never let a fresh side lend its timestamp to stale mirrored depth."""
        no_at = _confirmed(no, now_ms, max_age_ms)
        yes_at = _confirmed(yes, now_ms, max_age_ms)
        if no is None or yes is None or no_at is None or yes_at is None:
            return (
                no.clone() if no is not None and no_at is not None else None,
                yes.clone() if yes is not None and yes_at is not None else None,
            )
        left, right = self.project(no, yes)
        # A simulated delayed fill needs proof for both legs after
        # its arrival deadline, even on a cache hit.
        left.validated_at_ms = right.validated_at_ms = min(no_at, yes_at)
        return left, right

    def project(
        self, no: LocalOrderBook, yes: LocalOrderBook
    ) -> tuple[LocalOrderBook, LocalOrderBook]:
        if not no.synchronized or not yes.synchronized:
            return no.clone(), yes.clone()
        item = self._cache.get(no.token_id)
        if (
            item is None
            or item.no_raw is not no
            or item.yes_raw is not yes
            or item.no.revision is not no.revision
            or item.yes.revision is not yes.revision
        ):
            self.misses += 1
            item = _Projection(no, yes, no.clone(), yes.clone())
            merge_complementary_liquidity(item.no, item.yes)
            self._cache[no.token_id] = item
        else:
            self.hits += 1
        projected = item.no.clone(), item.yes.clone()
        for raw, view in ((no, projected[0]), (yes, projected[1])):
            view.validated_at_ms = raw.validated_at_ms
            view.tick_size = raw.tick_size
            view.min_order_size = raw.min_order_size
        return projected


def _confirmed(book: LocalOrderBook | None, now_ms: int, max_age_ms: float) -> int | None:
    if book is None or not book.synchronized:
        return None
    at = book.validated_at_ms or book.received_at_ms
    return at if at is not None and 0 <= now_ms - at <= max_age_ms else None


def current_snapshot(
    stream: LocalOrderBook, cached: LocalOrderBook | None, validated_at_ms: int | None = None
) -> LocalOrderBook:
    """Never roll back a newer REST snapshot or merge into the raw stream."""
    if (
        cached is not None
        and cached.synchronized
        and (
            stream.revision is cached.revision
            or (
                stream.timestamp_ms is not None
                and cached.timestamp_ms is not None
                and stream.timestamp_ms < cached.timestamp_ms
            )
            or (
                cached.received_at_ms is not None
                and stream.received_at_ms is not None
                and stream.received_at_ms < cached.received_at_ms
            )
        )
    ):
        snapshot = cached
    else:
        snapshot = stream.clone()
        if cached is not None:
            snapshot.tick_size = cached.tick_size
            snapshot.min_order_size = cached.min_order_size
    if validated_at_ms is not None:
        snapshot.validated_at_ms = max(validated_at_ms, snapshot.validated_at_ms or 0)
    return snapshot
