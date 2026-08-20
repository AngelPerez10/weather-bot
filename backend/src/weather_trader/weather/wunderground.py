from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from .aviation_weather import WeatherProviderError


@dataclass(frozen=True)
class PrimaryDailyExtrema:
    """Snapshot of the exact Daily Observations table named by the contract."""

    station_id: str
    local_date: date
    maximum_celsius: Decimal
    minimum_celsius: Decimal
    latest_observed_at: datetime
    fetched_at: datetime
    source_url: str
    observation_count: int


class _ObservationsTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._row: list[str] = []
        self._cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "table" and "observations-table" in (attributes.get("class") or "").split():
            self._in_table = True
        elif self._in_table and tag == "tr":
            self._in_row = True
            self._row = []
        elif self._in_row and tag == "td":
            self._in_cell = True
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._in_cell:
            self._row.append(" ".join("".join(self._cell).split()))
            self._in_cell = False
        elif tag == "tr" and self._in_row:
            if self._row:
                self.rows.append(self._row)
            self._in_row = False
        elif tag == "table" and self._in_table:
            self._in_table = False


class WeatherUndergroundDailyProvider:
    """Reads the exact public history table used to settle weather markets.

    METAR remains useful as a low-latency trigger, but it is not accepted as a
    substitute for this table.  The provider deliberately supports only
    Weather Underground history URLs and preserves the dated URL it fetched.
    """

    name = "wunderground_daily_observations"
    _temperature = re.compile(r"(-?\d+(?:\.\d+)?)\s*°\s*([CF])", re.IGNORECASE)

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 8,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": "weather-trader/0.1 primary-source-audit",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        self._owns_client = client is None
        self.request_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def daily_extrema(
        self,
        *,
        source_url: str,
        station_id: str,
        timezone: str,
        local_date: date,
    ) -> PrimaryDailyExtrema:
        dated_url = self._dated_url(source_url, local_date)
        self.request_count += 1
        try:
            response = await self._client.get(dated_url)
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise WeatherProviderError(
                f"{self.name} could not fetch the contract source"
            ) from error

        parser = _ObservationsTableParser()
        parser.feed(response.text)
        observations: list[tuple[datetime, Decimal]] = []
        for row in parser.rows:
            if len(row) < 2:
                continue
            observed_at = self._local_timestamp(row[0], local_date, timezone)
            temperature = self._temperature_celsius(row[1])
            if observed_at is not None and temperature is not None:
                observations.append((observed_at, temperature))
        if not observations:
            raise WeatherProviderError(f"{self.name} returned no Daily Observations rows")
        temperatures = [temperature for _, temperature in observations]
        fetched_at = datetime.now(UTC)
        return PrimaryDailyExtrema(
            station_id=station_id.strip().upper(),
            local_date=local_date,
            maximum_celsius=max(temperatures),
            minimum_celsius=min(temperatures),
            latest_observed_at=max(observed_at for observed_at, _ in observations),
            fetched_at=fetched_at,
            source_url=dated_url,
            observation_count=len(observations),
        )

    @staticmethod
    def _dated_url(source_url: str, local_date: date) -> str:
        parsed = urlparse(source_url)
        if (parsed.hostname or "").casefold() not in {
            "wunderground.com",
            "www.wunderground.com",
        }:
            raise WeatherProviderError("primary source is not a Weather Underground history URL")
        path = parsed.path.rstrip("/")
        path = re.sub(r"/date/\d{4}-\d{1,2}-\d{1,2}$", "", path)
        if "/history/daily/" not in path:
            raise WeatherProviderError(
                "primary source is not a daily Weather Underground history URL"
            )
        return (
            f"{parsed.scheme or 'https'}://{parsed.netloc}{path}"
            f"/date/{local_date.year}-{local_date.month}-{local_date.day}"
        )

    @classmethod
    def _temperature_celsius(cls, value: str) -> Decimal | None:
        match = cls._temperature.search(value)
        if match is None:
            return None
        temperature = Decimal(match.group(1))
        if match.group(2).upper() == "F":
            temperature = (temperature - Decimal(32)) * Decimal(5) / Decimal(9)
        return temperature

    @staticmethod
    def _local_timestamp(value: str, local_date: date, timezone: str) -> datetime | None:
        try:
            local_time = datetime.strptime(value.strip(), "%I:%M %p").time()
            return datetime.combine(local_date, local_time, tzinfo=ZoneInfo(timezone)).astimezone(
                UTC
            )
        except (ValueError, KeyError):
            return None
