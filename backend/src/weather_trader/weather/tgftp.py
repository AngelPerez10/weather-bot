from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from weather_trader.domain.models import Observation

from .aviation_weather import WeatherProviderError
from .metar_text import decode_temperature_celsius


class TgftpObservationProvider:
    """NWS raw-text METAR feed, the lowest-latency public distribution path.

    ``aviationweather.gov`` re-publishes through its own API and measured
    75-120s behind its own receipt timestamp; this server writes the raw report
    straight out of the NWS text pipeline and measured 21-87s ahead of it on the
    same reports. Only the raw METAR is trusted, so the two paths can never
    disagree about what a station said - just about how soon we hear it.

    One file per station means cost scales with station count rather than with
    batches, so the caller must keep the polled set small and ranked. Every
    request is conditional: unchanged stations answer ``304`` and cost almost
    nothing, which is what makes a few-second loop defensible against a
    public government server.
    """

    name = "nws_tgftp_metar"
    # No vendor quota to divide across a day; the caller's own interval and
    # station ranking are the only limits, so this stays ``None`` and the
    # runtime skips its budget-derived interval entirely.
    daily_request_budget: int | None = None
    _max_attempts = 2

    def __init__(
        self,
        *,
        base_url: str = "https://tgftp.nws.noaa.gov",
        station_limit: int = 12,
        max_concurrency: int = 8,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"User-Agent": "weather-trader/0.1"},
            timeout=8,
        )
        self._owns_client = client is None
        self.station_limit = max(1, station_limit)
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        # Station -> (Last-Modified header, raw report, report timestamp). Keyed
        # by station and therefore bounded by the polled universe.
        self._cache: dict[str, tuple[str | None, str, datetime, datetime | None]] = {}
        self.request_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def requests_per_refresh(self, station_count: int) -> int:
        return max(1, station_count)

    async def latest_observations_for_stations(
        self, station_ids: list[str]
    ) -> list[Observation]:
        normalized = sorted({self._icao(station_id) for station_id in station_ids})
        if not normalized:
            return []
        results = await asyncio.gather(
            *(self._fetch(station_id) for station_id in normalized),
            return_exceptions=True,
        )
        observations = [item for item in results if isinstance(item, Observation)]
        if not observations and any(
            isinstance(item, BaseException) for item in results
        ):
            raise WeatherProviderError(f"{self.name} did not return any station")
        return observations

    async def _fetch(self, station_id: str) -> Observation | None:
        last_error: Exception | None = None
        for attempt in range(self._max_attempts):
            try:
                async with self._semaphore:
                    return await self._request(station_id)
            except (WeatherProviderError, httpx.RequestError) as exc:
                last_error = exc
                if attempt + 1 < self._max_attempts:
                    await asyncio.sleep(0.25 * (2**attempt))
        raise WeatherProviderError(
            f"{self.name} exhausted retries for {station_id}"
        ) from last_error

    async def _request(self, station_id: str) -> Observation | None:
        cached = self._cache.get(station_id)
        headers: dict[str, str] = {}
        if cached is not None and cached[0]:
            headers["If-Modified-Since"] = cached[0]
        self.request_count += 1
        response = await self._client.get(
            f"/data/observations/metar/stations/{station_id}.TXT", headers=headers
        )
        received_at = datetime.now(UTC)
        if response.status_code == 304:
            # The file is unchanged, which still proves the feed answered just
            # now. Re-emitting the cached report lets the runtime record that
            # confirmation; it keeps the original first-arrival time itself.
            if cached is None:
                return None
            return self._observation(
                station_id, cached[1], cached[2], received_at, cached[3]
            )
        if response.status_code != 200:
            raise WeatherProviderError(
                f"{self.name} request failed: {response.status_code}"
            )
        parsed = self._parse(response.text)
        if parsed is None:
            return None
        raw_report, reported_at = parsed
        last_modified = response.headers.get("last-modified")
        # The file's write time is when NWS itself published the report, which
        # is the only provider-side clock this feed exposes.
        published_at = self._http_date(last_modified)
        self._cache[station_id] = (
            last_modified,
            raw_report,
            reported_at,
            published_at,
        )
        return self._observation(
            station_id, raw_report, reported_at, received_at, published_at
        )

    def _observation(
        self,
        station_id: str,
        raw_report: str,
        reported_at: datetime,
        received_at: datetime,
        published_at: datetime | None = None,
    ) -> Observation | None:
        temperature = decode_temperature_celsius(raw_report)
        if temperature is None:
            return None
        upper = f" {raw_report.upper()} "
        flags = ["correction"] if " COR " in upper else []
        return Observation(
            station_id=station_id,
            observed_at=reported_at,
            received_at=received_at,
            provider_received_at=published_at,
            temperature_original=temperature,
            original_unit="C",
            temperature_celsius=temperature,
            source=self.name,
            report_type=raw_report.split(maxsplit=1)[0].upper(),
            raw_report=raw_report,
            quality_flags=tuple(flags),
            corrected="correction" in flags,
            # Coded METAR/SPECI text is the official report the resolution
            # page's hourly view keeps, never an interim five-minute reading.
            hourly_report=True,
        )

    @staticmethod
    def _parse(body: str) -> tuple[str, datetime] | None:
        """Split the two-line station file into its report and its timestamp.

        The header line carries the report time to the minute, which the raw
        ``ddhhmmZ`` group cannot supply on its own without knowing the month.
        """

        lines = [line.strip() for line in body.strip().splitlines() if line.strip()]
        if len(lines) < 2:
            return None
        try:
            reported_at = datetime.strptime(lines[0], "%Y/%m/%d %H:%M").replace(
                tzinfo=UTC
            )
        except ValueError:
            return None
        return lines[1], reported_at

    @staticmethod
    def _http_date(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    @staticmethod
    def _icao(station_id: str) -> str:
        normalized = station_id.strip().upper()
        if len(normalized) != 4 or not normalized.isalpha():
            raise WeatherProviderError(
                "tgftp provider requires a four-letter ICAO station ID"
            )
        return normalized
