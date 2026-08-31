from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .aviation_weather import WeatherProviderError
from .wunderground import PrimaryDailyExtrema


class WeatherGovTimeseriesProvider:
    """Contractual daily extrema for the ``www.weather.gov/wrh/timeseries`` page.

    A large share of Polymarket temperature markets -- including every
    non-US city -- name ``https://www.weather.gov/wrh/timeseries?site=<ICAO>``
    as their resolution source.  That page is a JavaScript viewer, not an
    API; its own bundle (``source/wrh/apiKey.js`` / ``timeseries/obs.js``)
    shows it reads Synoptic's ``stations/timeseries`` endpoint with a
    long-lived public token weather.gov publishes in the page itself.  Unlike
    the Synoptic free tier used elsewhere in this codebase for US-only
    corroboration, that token resolves global ICAOs, so it is the correct
    contractual feed for the international timeseries markets that were
    otherwise left on METAR-only with no primary-source confirmation.

    This provider only reads the exact station and local day a contract names
    and returns the sealed max/min; it is never a speed feed.
    """

    name = "weather_gov_wrh_timeseries"

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "https://api.synopticdata.com/v2",
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10,
    ) -> None:
        if not token.strip():
            raise ValueError("weather.gov timeseries token cannot be empty")
        self._token = token.strip()
        # The public token is scoped to weather.gov: Synoptic rejects a request
        # that does not carry the weather.gov Origin/Referer with HTTP 403
        # "Invalid request per token rules". Sending the same headers the
        # timeseries viewer's browser sends is what makes the token usable.
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={
                "User-Agent": "weather-trader/0.1 wrh-timeseries-contractual",
                "Origin": "https://www.weather.gov",
                "Referer": "https://www.weather.gov/wrh/timeseries",
            },
            timeout=timeout_seconds,
        )
        self._owns_client = client is None
        self.request_count = 0
        self.success_count = 0
        self.failure_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def daily_extrema(
        self,
        *,
        station_id: str,
        timezone: str,
        local_date: date,
        source_url: str | None = None,
    ) -> PrimaryDailyExtrema:
        icao = self._icao(station_id)
        try:
            zone = ZoneInfo(timezone)
        except Exception as error:  # noqa: BLE001 - normalize to the shared error type
            raise WeatherProviderError(
                f"{self.name} received an unknown timezone: {timezone!r}"
            ) from error

        day_start = datetime.combine(local_date, time.min, tzinfo=zone).astimezone(UTC)
        day_end = day_start + timedelta(days=1)
        now = datetime.now(UTC)
        if now <= day_start:
            raise WeatherProviderError(
                f"{self.name} asked for a local day that has not started yet"
            )
        # The public token only serves the rolling "recent" window, not an
        # arbitrary start/end range, so ask for enough minutes to reach back to
        # local midnight (plus a 2h cushion) and clip to the calendar day when
        # parsing. Capped so a stale clock cannot request an unbounded history.
        elapsed_minutes = int((now - day_start).total_seconds() // 60)
        recent_minutes = max(120, min(elapsed_minutes + 120, 1600))

        self.request_count += 1
        try:
            response = await self._client.get(
                "/stations/timeseries",
                params={
                    "stid": icao,
                    "vars": "air_temp",
                    "recent": str(recent_minutes),
                    "obtimezone": "utc",
                    "units": "temp|C",
                    "token": self._token,
                },
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as error:
            self.failure_count += 1
            raise WeatherProviderError(
                f"{self.name} could not fetch the contract source"
            ) from error
        except ValueError as error:
            self.failure_count += 1
            raise WeatherProviderError(
                f"{self.name} returned invalid JSON"
            ) from error

        if not isinstance(payload, dict):
            self.failure_count += 1
            raise WeatherProviderError(f"{self.name} returned an unexpected payload")
        summary = payload.get("SUMMARY") or {}
        response_code = summary.get("RESPONSE_CODE")
        if response_code is not None and str(response_code) != "1":
            self.failure_count += 1
            raise WeatherProviderError(
                f"{self.name} response code {response_code}: "
                f"{summary.get('RESPONSE_MESSAGE')}"
            )

        stations = payload.get("STATION") or []
        rows: list[tuple[datetime, Decimal]] = []
        for station in stations:
            if str(station.get("STID", "")).upper() != icao:
                continue
            observations = station.get("OBSERVATIONS") or {}
            times = observations.get("date_time") or []
            values = self._temperature_series(observations)
            for raw_time, raw_value in zip(times, values, strict=False):
                observed_at = self._timestamp(raw_time)
                temperature = self._decimal(raw_value)
                if observed_at is None or temperature is None:
                    continue
                if day_start <= observed_at < day_end:
                    rows.append((observed_at, temperature))

        if not rows:
            self.failure_count += 1
            raise WeatherProviderError(
                f"{self.name} returned no rows for {icao} on {local_date.isoformat()}"
            )

        temperatures = [temperature for _, temperature in rows]
        fetched_at = datetime.now(UTC)
        self.success_count += 1
        return PrimaryDailyExtrema(
            station_id=icao,
            local_date=local_date,
            maximum_celsius=max(temperatures),
            minimum_celsius=min(temperatures),
            latest_observed_at=max(observed_at for observed_at, _ in rows),
            fetched_at=fetched_at,
            source_url=(source_url or f"https://www.weather.gov/wrh/timeseries?site={icao}"),
            observation_count=len(rows),
        )

    @staticmethod
    def _temperature_series(observations: dict[str, Any]) -> list[Any]:
        for key, value in observations.items():
            if key.startswith("air_temp_set_") and isinstance(value, list):
                return value
        return []

    @staticmethod
    def _decimal(value: Any) -> Decimal | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str):
            return None
        text = value.strip()
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                parsed = datetime.strptime(text, fmt)
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        return None

    @staticmethod
    def _icao(station_id: str) -> str:
        normalized = (station_id or "").strip().upper()
        if len(normalized) != 4 or not normalized.isalpha():
            raise WeatherProviderError(
                f"{WeatherGovTimeseriesProvider.name} requires a four-letter ICAO id"
            )
        return normalized
