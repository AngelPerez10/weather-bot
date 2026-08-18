from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

import httpx

from weather_trader.domain.models import StationMetadata

from .contracts import WeatherProvider


@dataclass(frozen=True)
class SourceHealth:
    accessible: bool
    checked_at: datetime
    reason: str | None = None


@dataclass(frozen=True)
class StationValidation:
    valid: bool
    metadata: StationMetadata | None
    reason: str | None = None


class ResolutionSourceVerifier:
    """Checks the exact resolution URL; it never substitutes a secondary source."""

    def __init__(
        self, allowed_hosts: frozenset[str], client: httpx.AsyncClient | None = None
    ) -> None:
        self._allowed_hosts = frozenset(host.lower() for host in allowed_hosts)
        self._client = client or httpx.AsyncClient(timeout=10, follow_redirects=False)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def verify(self, source_url: str | None) -> SourceHealth:
        now = datetime.now(UTC)
        if not source_url:
            return SourceHealth(False, now, "resolution_source_missing")
        host = (urlparse(source_url).hostname or "").lower()
        if not host or host not in self._allowed_hosts:
            return SourceHealth(False, now, "resolution_source_host_not_allowed")
        try:
            response = await self._client.get(
                source_url, headers={"Range": "bytes=0-0"}
            )
        except httpx.HTTPError:
            return SourceHealth(False, now, "resolution_source_unreachable")
        if 200 <= response.status_code < 300:
            return SourceHealth(True, now)
        return SourceHealth(
            False, now, f"resolution_source_http_{response.status_code}"
        )


class StationValidator:
    async def validate(
        self, provider: WeatherProvider, station_id: str
    ) -> StationValidation:
        try:
            metadata = await provider.station_metadata(station_id)
        # Protocol implementations may raise provider-specific errors; this boundary
        # translates every failure into auditable NO_TRADE evidence.
        except Exception as error:  # noqa: BLE001
            return StationValidation(
                False, None, f"station_unavailable:{type(error).__name__}"
            )
        if metadata.station_id.strip().upper() != station_id.strip().upper():
            return StationValidation(False, metadata, "station_identifier_mismatch")
        return StationValidation(True, metadata)
