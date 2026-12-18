from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from weather_trader.domain.models import Observation, StationMetadata
from weather_trader.weather.aviation_quota import AviationQuota, retry_after_seconds


class WeatherProviderError(RuntimeError):
    """Raised when an official provider cannot provide an auditable observation."""


class AviationRateLimited(WeatherProviderError):
    """No per-station retry or splitting can fix a host-wide limit."""

    def __init__(self, quota: AviationQuota) -> None:
        self.retry_after_seconds = max(1, quota.weather_retry_seconds)
        self.reason = "http_429" if quota.blocked_seconds else "request_budget"
        super().__init__(f"AWC {self.reason}, retry in {self.retry_after_seconds}s")


class _MetarResponseAtLimit(WeatherProviderError):
    pass


async def _run_batches[T](*batches: Coroutine[Any, Any, T]) -> list[T]:
    """Do not leave recursive requests running after the first host-wide failure."""
    tasks = [asyncio.create_task(batch) for batch in batches]
    try:
        return list(await asyncio.gather(*tasks))
    finally:
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


class AviationWeatherProvider:
    """Official NOAA Aviation Weather METAR provider for ICAO stations.

    The API is rate-limited, so this adapter never polls internally; its caller owns
    scheduling, caching and per-station locks. It stores both AWC receipt time and
    the time this process received the payload to prevent look-ahead in replay.
    """

    name = "noaa_aviation_weather"
    _base_url = "https://aviationweather.gov"
    # A measured full-universe request returned 48 stations in ~70ms, so the
    # old 8-station split cost six round trips for no latency benefit. Two
    # chunks keep one transient 502 from taking the whole universe with it,
    # which is what the halving recovery below exists to contain.
    _station_chunk_size = 24
    _metar_response_limit = 400
    _max_chunk_attempts = 3

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            headers={"User-Agent": "weather-trader/0.1"},
            timeout=10,
        )
        self._owns_client = client is None
        self.quota = AviationQuota()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def latest_observation(self, station_id: str) -> Observation:
        observations = await self._fetch_metars(station_id)
        if not observations:
            raise WeatherProviderError(
                f"No METAR available for ICAO station {station_id}"
            )
        return max(observations, key=lambda item: item.observed_at)

    async def observations_for_day(
        self, station_id: str, local_date: date
    ) -> list[Observation]:
        # AWC's `date` query selects one instant, not a full daily series. Fetch a
        # bounded history and let the caller apply the market's local timezone.
        observations = await self._fetch_metars(station_id, hours=48)
        return sorted(observations, key=lambda item: item.observed_at)

    async def observations_for_stations(
        self, station_ids: list[str], *, hours: int = 48
    ) -> list[Observation]:
        """Fetch ICAO stations in bounded, retryable AWC requests.

        A single large request is fragile: transient 502s from AWC used to abort
        the whole paper cycle. Small concurrent chunks preserve rate-limit headroom
        and allow successful stations to update even when one chunk is unavailable.
        """
        normalized = sorted({self._icao(station_id) for station_id in station_ids})
        if not normalized:
            return []
        # Reserve space for one routine and one special report per hour.
        # A busy station can still exceed this estimate; the actual cap below
        # is authoritative and forces the request to be split again.
        chunk_size = max(1, min(
            self._station_chunk_size, (self._metar_response_limit - 1) // (2 * max(1, hours))
        ))
        chunks = [
            normalized[offset : offset + chunk_size]
            for offset in range(0, len(normalized), chunk_size)
        ]
        semaphore = asyncio.Semaphore(2)
        window_end = datetime.now(UTC)

        async def request_chunk(
            chunk: list[str], window_hours: int = hours, ending: datetime | None = None
        ) -> list[Observation]:
            async with semaphore:
                return await self._fetch_metars(
                    ",".join(chunk),
                    hours=window_hours,
                    date_value=None if ending is None else f"{ending:%Y%m%d_%H%M}",
                )

        async def fetch_station_window(
            station: str, window_hours: int, ending: datetime
        ) -> list[Observation]:
            """One station whose window still truncates: halve the window.

            Half-hourly stations send 384 routine reports in 8 days and SPECIs
            in bad weather push them past AWC's 400-row cap (2026-11-23). One
            such station used to abort the whole 7-day history refresh.
            """

            try:
                return await request_chunk(
                    [station],
                    window_hours,
                    None if ending == window_end else ending,
                )
            except _MetarResponseAtLimit:
                if window_hours < 2:
                    raise
            recent = window_hours // 2
            halves = await _run_batches(
                fetch_station_window(station, recent, ending),
                fetch_station_window(
                    station, window_hours - recent, ending - timedelta(hours=recent)
                ),
            )
            unique = {
                (item.station_id, item.observed_at): item
                for half in halves
                for item in half
            }
            return list(unique.values())

        async def fetch_chunk(chunk: list[str]) -> list[Observation]:
            for attempt in range(self._max_chunk_attempts):
                try:
                    return await request_chunk(chunk)
                except _MetarResponseAtLimit:
                    # A replay of the same query would still truncate.
                    if len(chunk) == 1:
                        return await fetch_station_window(chunk[0], hours, window_end)
                    break
                except AviationRateLimited:
                    raise
                except (WeatherProviderError, httpx.RequestError):
                    if attempt + 1 < self._max_chunk_attempts:
                        await asyncio.sleep(0.5 * (2**attempt))
            if len(chunk) == 1:
                return []
            # Isolate a persistently failing station instead of losing every
            # valid observation that happened to share its original request.
            midpoint = len(chunk) // 2
            recovered = await _run_batches(
                fetch_chunk(chunk[:midpoint]),
                fetch_chunk(chunk[midpoint:]),
            )
            return [observation for result in recovered for observation in result]

        results = await _run_batches(*(fetch_chunk(chunk) for chunk in chunks))
        return [observation for result in results for observation in result]

    async def station_metadata(self, station_id: str) -> StationMetadata:
        normalized = self._icao(station_id)
        metadata = await self.station_metadata_for_stations([normalized])
        try:
            return metadata[normalized]
        except KeyError as error:
            raise WeatherProviderError(
                f"Station metadata unavailable for {station_id}"
            ) from error

    async def station_metadata_for_stations(
        self, station_ids: list[str]
    ) -> dict[str, StationMetadata]:
        """Fetch station coordinates in bounded batches for forecast preloading."""

        normalized = sorted({self._icao(station_id) for station_id in station_ids})
        if not normalized:
            return {}
        chunks = [
            normalized[offset : offset + self._station_chunk_size]
            for offset in range(0, len(normalized), self._station_chunk_size)
        ]
        semaphore = asyncio.Semaphore(2)

        async def request_chunk(chunk: list[str]) -> dict[str, StationMetadata]:
            async with semaphore:
                payload = await self._get_json(
                    "/api/data/stationinfo",
                    {"ids": ",".join(chunk), "format": "json"},
                )
            return {
                station.station_id: station
                for record in self._records(payload)
                if (station := self._station_metadata(record)) is not None
            }

        async def fetch_chunk(chunk: list[str]) -> dict[str, StationMetadata]:
            for attempt in range(self._max_chunk_attempts):
                try:
                    return await request_chunk(chunk)
                except AviationRateLimited:
                    raise
                except (WeatherProviderError, httpx.RequestError):
                    if attempt + 1 < self._max_chunk_attempts:
                        await asyncio.sleep(0.5 * (2**attempt))
            if len(chunk) == 1:
                return {}
            midpoint = len(chunk) // 2
            recovered = await _run_batches(
                fetch_chunk(chunk[:midpoint]),
                fetch_chunk(chunk[midpoint:]),
            )
            return {
                station_id: station
                for result in recovered
                for station_id, station in result.items()
            }

        results = await _run_batches(*(fetch_chunk(chunk) for chunk in chunks))
        return {
            station_id: station
            for result in results
            for station_id, station in result.items()
        }

    def _station_metadata(self, record: Mapping[str, Any]) -> StationMetadata | None:
        raw_station_id = str(record.get("icaoId") or "").strip().upper()
        try:
            station_id = self._icao(raw_station_id)
        except WeatherProviderError:
            return None
        return StationMetadata(
            station_id=station_id,
            name=str(record.get("name") or record.get("site") or station_id),
            latitude=self._decimal_or_none(record.get("lat")),
            longitude=self._decimal_or_none(record.get("lon")),
            elevation_meters=self._decimal_or_none(record.get("elev")),
            source=self.name,
        )

    async def _fetch_metars(
        self,
        station_id: str,
        date_value: str | None = None,
        hours: int | None = None,
    ) -> list[Observation]:
        ids = ",".join(self._icao(item) for item in station_id.split(","))
        params = {"ids": ids, "format": "json"}
        if date_value is not None:
            params["date"] = date_value
        if hours is not None:
            params["hours"] = str(hours)
        payload = await self._get_json("/api/data/metar", params)
        received_at = datetime.now(UTC)
        records = self._records(payload)
        if len(records) >= self._metar_response_limit:
            raise _MetarResponseAtLimit("AWC METAR response may be truncated")
        observations: list[Observation] = []
        for record in records:
            if record.get("temp") is None:
                continue
            try:
                observations.append(self._observation(record, received_at))
            except (WeatherProviderError, ValueError, ArithmeticError):
                continue
        return observations

    async def _get_json(self, path: str, params: Mapping[str, str]) -> Any:
        if not await self.quota.reserve():
            raise AviationRateLimited(self.quota)
        response = await self._client.get(path, params=params)
        if response.status_code == 429:
            delay = retry_after_seconds(response.headers.get("Retry-After"), datetime.now(UTC))
            self.quota.back_off(delay or 60)
            raise AviationRateLimited(self.quota)
        if response.status_code == 204:
            return []
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise WeatherProviderError(
                f"{self.name} request failed: {error.response.status_code}"
            ) from error
        return response.json()

    def _observation(
        self, record: Mapping[str, Any], received_at: datetime
    ) -> Observation:
        # `obsTime` is the actual observation instant (the 1051Z in the coded
        # text); `reportTime` is the *nominal* hour AWC files it under, rounded
        # up (11:00Z). Reading the nominal hour used to push every 23:51 local
        # report into the next local day, so a US station's "today" maximum
        # started the day at last evening's temperature (KLGA 2026-09-12:
        # 22.2C from the 0351Z report against an hourly maximum of 21.1C), a
        # spurious disagreement with the contractual feed every morning.
        observed_at: datetime | None = None
        if record.get("obsTime") is not None:
            try:
                observed_at = datetime.fromtimestamp(int(record["obsTime"]), UTC)
            except (TypeError, ValueError, OverflowError, OSError):
                observed_at = None
        if observed_at is None:
            observed_at = self._timestamp(record.get("reportTime"))
        if observed_at is None:
            raise WeatherProviderError(
                "METAR record did not contain an observation timestamp"
            )
        provider_received_at = self._timestamp(record.get("receiptTime"))
        flags: list[str] = []
        if record.get("qcField") not in (None, 0, "0"):
            flags.append("provider_quality_flagged")
        if provider_received_at and provider_received_at < observed_at:
            flags.append("provider_receipt_before_observation")
        raw_report = str(record["rawOb"]) if record.get("rawOb") else None
        report_type = record.get("metarType")
        if not report_type and raw_report:
            first_word = raw_report.split(maxsplit=1)[0].upper() if raw_report.strip() else ""
            if first_word in {"METAR", "SPECI"}:
                report_type = first_word
        return Observation(
            station_id=self._icao(str(record.get("icaoId") or "")),
            observed_at=observed_at,
            received_at=received_at,
            provider_received_at=provider_received_at,
            temperature_original=Decimal(str(record["temp"])),
            original_unit="C",
            temperature_celsius=Decimal(str(record["temp"])),
            source=self.name,
            report_type=str(report_type) if report_type else None,
            raw_report=raw_report,
            quality_flags=tuple(flags),
            # A METAR/SPECI is the official coded report -- the very row the
            # resolution page's "Show Hourly Data" view keeps -- never one of
            # the interim five-minute sensor readings that view drops.
            hourly_report=True,
        )

    @staticmethod
    def _records(payload: Any) -> list[Mapping[str, Any]]:
        if isinstance(payload, dict) and isinstance(payload.get("value"), list):
            return [
                record for record in payload["value"] if isinstance(record, Mapping)
            ]
        if isinstance(payload, list):
            return [record for record in payload if isinstance(record, Mapping)]
        return []

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        return (
            parsed.replace(tzinfo=UTC)
            if parsed.tzinfo is None
            else parsed.astimezone(UTC)
        )

    @staticmethod
    def _decimal_or_none(value: Any) -> Decimal | None:
        return Decimal(str(value)) if value is not None else None

    @staticmethod
    def _icao(station_id: str) -> str:
        normalized = station_id.strip().upper()
        if len(normalized) != 4 or not normalized.isalpha():
            raise WeatherProviderError(
                "Aviation Weather provider requires a four-letter ICAO station ID"
            )
        return normalized
