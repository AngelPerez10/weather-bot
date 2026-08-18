from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class ReplayEvent:
    observed_at: datetime
    received_at: datetime
    kind: str
    payload: dict[str, Any]


class EventDrivenReplay:
    """Releases events only when they were available to the historical decision."""

    def __init__(self, events: list[ReplayEvent]) -> None:
        self._events = tuple(sorted(events, key=lambda event: event.received_at))

    def available_at(self, decision_time: datetime) -> tuple[ReplayEvent, ...]:
        return tuple(
            event for event in self._events if event.received_at <= decision_time
        )
