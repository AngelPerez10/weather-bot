from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from urllib.parse import parse_qs, urlparse

import httpx

from weather_trader.domain.models import StationMetadata
from weather_trader.weather.aviation_quota import AviationQuota, retry_after_seconds

from .contracts import WeatherProvider


@dataclass(frozen=True)
class SourceHealth:
    accessible: bool
    checked_at: datetime
    reason: str | None = None
    retry_after_seconds: int | None = None


def _future_report_retry(query: str, now: datetime) -> int | None:
    """An observed scheduling hint for rejected future dates, never a proof."""
    try:
        dates = parse_qs(query, max_num_fields=16).get("date", [])
        if len(dates) != 1:
            return None
        requested = datetime.fromisoformat(dates[0])
        if requested.tzinfo is None or requested <= now:
            return None
        # AWC accepted requests ~47h ahead but rejected ~49h. Recheck
        # periodically even if this undocumented boundary changes.
        until_window = (requested - now - timedelta(hours=48)).total_seconds()
    except (ValueError, OverflowError):
        return None
    return min(6 * 3600, max(60, ceil(until_window) + 60))


@dataclass(frozen=True)
class StationValidation:
    valid: bool
    metadata: StationMetadata | None
    reason: str | None = None


class ResolutionSourceVerifier:
    """Checks the exact resolution URL; it never substitutes a secondary source."""

    def __init__(
        self,
        allowed_hosts: frozenset[str],
        client: httpx.AsyncClient | None = None,
        *,
        aviation_quota: AviationQuota | None = None,
        timeout_seconds: float = 10,
    ) -> None:
        self._allowed_hosts = frozenset(host.lower() for host in allowed_hosts)
        self._client = client or httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": "weather-trader/0.1"},
        )
        self._owns_client = client is None
        self._aviation_quota = aviation_quota

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def verify(self, source_url: str | None) -> SourceHealth:
        now = datetime.now(UTC)
        if not source_url:
            return SourceHealth(False, now, "resolution_source_missing")
        try:
            parsed = urlparse(source_url)
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return SourceHealth(False, now, "resolution_source_host_not_allowed")
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or port not in (None, 443)
            or host not in self._allowed_hosts
        ):
            return SourceHealth(False, now, "resolution_source_host_not_allowed")
        quota = self._aviation_quota if host == "aviationweather.gov" else None
        if quota is not None and not await quota.reserve(probe=True):
            return SourceHealth(False, now, "verification_deferred", quota.probe_retry_seconds)
        try:
            response = await self._client.get(source_url, headers={"Range": "bytes=0-0"})
        except httpx.HTTPError:
            return SourceHealth(False, now, "resolution_source_unreachable")
        if 200 <= response.status_code < 300:
            return SourceHealth(True, now)
        retry = retry_after_seconds(response.headers.get("Retry-After"), datetime.now(UTC))
        if (
            host == "aviationweather.gov"
            and parsed.path == "/api/data/metar"
            and response.status_code == 400
            and b"data is not available in the future for date" in response.content[:256].lower()
            and (delay := _future_report_retry(parsed.query, now)) is not None
        ):
            return SourceHealth(False, now, "source_date_unavailable", max(retry or 0, delay))
        if quota is not None and response.status_code == 429:
            quota.back_off(retry or 60)
        return SourceHealth(
            False,
            now,
            f"resolution_source_http_{response.status_code}",
            retry,
        )


class StationValidator:
    async def validate(self, provider: WeatherProvider, station_id: str) -> StationValidation:
        try:
            metadata = await provider.station_metadata(station_id)
        # Protocol implementations may raise provider-specific errors; this boundary
        # translates every failure into auditable NO_TRADE evidence.
        except Exception as error:  # noqa: BLE001
            return StationValidation(False, None, f"station_unavailable:{type(error).__name__}")
        if metadata.station_id.strip().upper() != station_id.strip().upper():
            return StationValidation(False, metadata, "station_identifier_mismatch")
        return StationValidation(True, metadata)
