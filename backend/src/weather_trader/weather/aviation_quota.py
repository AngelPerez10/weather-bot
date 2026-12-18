"""One rolling budget for the official METAR API and its contract URL probes."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
from email.utils import parsedate_to_datetime
from math import ceil
from time import monotonic


def retry_after_seconds(value: str | None, now: datetime) -> int | None:
    """RFC 9110 §10.2.3 supports both delta seconds and an HTTP date."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = (
            int(value)
            if value.isascii() and value.isdecimal()
            else ceil((parsedate_to_datetime(value) - now).total_seconds())
        )
    except (ValueError, TypeError, OverflowError):
        return None
    return min(86_400, max(0, seconds))


class AviationQuota:
    def __init__(
        self, *, per_minute: int = 90, weather_reserve: int = 30, spacing: float = 0.1
    ) -> None:
        if not 0 <= weather_reserve < per_minute or spacing < 0:
            raise ValueError("Invalid Aviation Weather request limits")
        self._limit = per_minute
        self._probe_limit = per_minute - weather_reserve
        self._spacing = spacing
        self._requests: deque[float] = deque()
        self._retry_at = 0.0
        self._lock = asyncio.Lock()
        self.deferred = 0
        self.deferred_weather = 0
        self.rate_limits = 0

    @property
    def last_minute(self) -> int:
        now = monotonic()
        while self._requests and self._requests[0] <= now - 60:
            self._requests.popleft()
        return len(self._requests)

    @property
    def blocked_seconds(self) -> int:
        """Time left on a server rejection. Local quota pressure is separate."""
        return max(0, ceil(self._retry_at - monotonic()))

    @property
    def weather_retry_seconds(self) -> int:
        available = self._retry_at
        if self.last_minute >= self._limit:
            available = max(available, self._requests[0] + 60)
        return max(0, ceil(available - monotonic()))

    @property
    def probe_retry_seconds(self) -> int:
        available = self._retry_at
        if self.last_minute >= self._probe_limit:
            available = max(available, self._requests[-self._probe_limit] + 60)
        return max(1, ceil(available - monotonic()))

    def back_off(self, delay: int) -> None:
        self.rate_limits += 1
        self._retry_at = max(self._retry_at, monotonic() + min(86_400, max(delay, 60)))

    async def reserve(self, *, probe: bool = False) -> bool:
        """Bound the wait for pacing. Never sleep through an outage or quota window."""
        deadline = monotonic() + 1.0
        limit = self._probe_limit if probe else self._limit
        while True:
            async with self._lock:
                count = self.last_minute
                now = monotonic()
                earliest = self._requests[-1] + self._spacing if count else now
                if count >= limit or self._retry_at > now or max(now, earliest) > deadline:
                    if probe:
                        self.deferred += 1
                    else:
                        self.deferred_weather += 1
                    return False
                if earliest <= now:
                    self._requests.append(now)
                    return True
            # Only normal inter-request pacing can sleep here.
            await asyncio.sleep(earliest - now)
