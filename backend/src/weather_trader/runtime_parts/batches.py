"""The unit of work of the persistence queue."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class _PaperPersistenceBatch:
    state: dict[str, object] | None
    signals: tuple[dict[str, object], ...]
    orders: tuple[dict[str, object], ...]
    positions: tuple[dict[str, object], ...]
    fills: tuple[dict[str, object], ...]
    # `state` drives TWO sinks with very different needs: the local checkpoint
    # file (the primary crash-recovery source, must track every portfolio
    # change) and the 2.78MB audit-database mirror (a fallback, only read when
    # the local file is gone). Gating `state` itself to throttle the database
    # silently throttled the local file too, which would have lost up to a
    # minute of fills on any restart -- so the throttle lives here instead.
    mirror_state_to_db: bool = False
