from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx

from weather_trader.domain.models import HKO_STATION_ID, Observation

from .aviation_weather import WeatherProviderError

HKT = ZoneInfo("Asia/Hong_Kong")
__all__ = ["HKO_STATION_ID", "HkoObservationProvider"]
_STATION_LABEL = "HK Observatory"


class HkoObservationProvider:
    """Hong Kong Observatory open data: the contract's own measurement.

    Hong Kong markets settle on the Observatory's "Absolute Daily Max/Min" from
    its finalised Daily Extract, to one decimal place. Its open-data CSVs publish
    the same instrument every minute: the current reading and the maximum and
    minimum since local midnight. Checked against 62 finalised days (31 highest,
    31 lowest, Oct 2026) the winning bin was always the *integer part* of that
    value (29.6 -> "29°C", 31.9 -> "31°C", 30.0 -> "30°C"), never the rounded
    one. So every row this provider emits carries ``floor(value)`` as its
    ``temperature_celsius``: the engine then reads a whole-degree reported
    market, exactly the shape it already handles, and a bin can only be called
    settled when the contract itself would call it. The raw tenths stay in
    ``temperature_original``.

    The since-midnight extremes are emitted as their own rows (one and two
    seconds before the reading) so the generic extrema code sees the true
    daily range even if this process started late in the day, while the
    newest row is still the current reading.
    """

    name = "hko_open_data"
    daily_request_budget: int | None = None
    _BASE = "https://data.weather.gov.hk/weatherAPI/hko_data/regional-weather/"
    _CURRENT = "latest_1min_temperature.csv"
    _EXTREMES = "latest_since_midnight_maxmin.csv"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base = (base_url or self._BASE).rstrip("/") + "/"
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": "weather-trader/0.1"}, timeout=8
        )
        self._owns_client = client is None
        # Per file: (Last-Modified header, parsed row). An unchanged file answers
        # 304, which is what makes a few-second poll courteous to a public server.
        self._cache: dict[str, tuple[str | None, dict[str, str]]] = {}
        self.request_count = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def latest_observations(self, now: datetime | None = None) -> list[Observation]:
        received_at = now or datetime.now(UTC)
        current, extremes = await self._fetch_rows(self._CURRENT), await self._fetch_rows(
            self._EXTREMES
        )
        return self.build_observations(
            current,
            extremes,
            received_at,
            current_published_at=self.published_at(self._CURRENT),
            extremes_published_at=self.published_at(self._EXTREMES),
        )

    def published_at(self, filename: str) -> datetime | None:
        """When the Observatory last rewrote a file (its Last-Modified header).

        This is the provider's own publication time; without it the engine's
        detection delay (received minus published) would read zero for every
        Hong Kong row and hide the real latency of every other feed.
        """
        cached = self._cache.get(filename)
        if cached is None or not cached[0]:
            return None
        try:
            return parsedate_to_datetime(cached[0]).astimezone(UTC)
        except (TypeError, ValueError):
            return None

    async def _fetch_rows(self, filename: str) -> dict[str, str]:
        headers: dict[str, str] = {}
        cached = self._cache.get(filename)
        if cached is not None and cached[0]:
            headers["If-Modified-Since"] = cached[0]
        self.request_count += 1
        try:
            response = await self._client.get(self._base + filename, headers=headers)
        except httpx.HTTPError as exc:
            raise WeatherProviderError(f"{self.name} request failed: {type(exc).__name__}") from exc
        if response.status_code == 304 and cached is not None:
            return cached[1]
        if response.status_code != 200:
            raise WeatherProviderError(f"{self.name} returned HTTP {response.status_code}")
        row = self.station_row(response.text)
        self._cache[filename] = (response.headers.get("last-modified"), row)
        return row

    @staticmethod
    def station_row(text: str) -> dict[str, str]:
        """The Observatory's row of one CSV, keyed by (stripped) column header."""
        reader = csv.reader(io.StringIO(text.lstrip("﻿")))
        header = next(reader, None)
        if not header:
            raise WeatherProviderError("hko_open_data returned an empty file")
        columns = [name.strip() for name in header]
        for row in reader:
            if len(row) == len(columns) and row[1].strip() == _STATION_LABEL:
                return dict(zip(columns, (cell.strip() for cell in row), strict=True))
        raise WeatherProviderError("hko_open_data has no Hong Kong Observatory row")

    @staticmethod
    def _reading(row: dict[str, str], prefix: str) -> Decimal | None:
        for column, value in row.items():
            if column.startswith(prefix):
                try:
                    number = Decimal(value)
                except (InvalidOperation, ValueError):
                    return None  # "N/A" or blank while the sensor is down
                return number if number.is_finite() else None
        return None

    @staticmethod
    def _observed_at(row: dict[str, str]) -> datetime:
        stamp = row.get("Date time", "")
        try:
            return datetime.strptime(stamp, "%Y%m%d%H%M").replace(tzinfo=HKT).astimezone(UTC)
        except ValueError as exc:
            raise WeatherProviderError(f"hko_open_data has an invalid timestamp: {stamp!r}") from exc

    def build_observations(
        self,
        current: dict[str, str],
        extremes: dict[str, str],
        received_at: datetime,
        *,
        current_published_at: datetime | None = None,
        extremes_published_at: datetime | None = None,
    ) -> list[Observation]:
        rows: list[Observation] = []
        observed_at = self._observed_at(current)
        reading = self._reading(current, "Air Temperature")
        if reading is not None:
            rows.append(
                self._row(reading, observed_at, received_at, current_published_at, "HKO_1MIN")
            )
        extreme_at = self._observed_at(extremes)
        high = self._reading(extremes, "Maximum Air Temperature")
        low = self._reading(extremes, "Minimum Air Temperature")
        # Stamped just before the reading so the newest row stays the current
        # temperature; the extremes only ever widen the day's range.
        stamp = min(extreme_at, observed_at) if reading is not None else extreme_at
        if high is not None:
            rows.append(
                self._row(
                    high,
                    stamp - timedelta(seconds=1),
                    received_at,
                    extremes_published_at,
                    "HKO_MAX_SINCE_MIDNIGHT",
                )
            )
        if low is not None:
            rows.append(
                self._row(
                    low,
                    stamp - timedelta(seconds=2),
                    received_at,
                    extremes_published_at,
                    "HKO_MIN_SINCE_MIDNIGHT",
                )
            )
        if not rows:
            raise WeatherProviderError("hko_open_data had no usable temperature")
        return rows

    def _row(
        self,
        value: Decimal,
        observed_at: datetime,
        received_at: datetime,
        published_at: datetime | None,
        kind: str,
    ) -> Observation:
        floor = value.to_integral_value(rounding=ROUND_FLOOR)
        return Observation(
            station_id=HKO_STATION_ID,
            observed_at=observed_at,
            received_at=received_at,
            temperature_original=value,
            original_unit="C",
            temperature_celsius=floor,
            source=self.name,
            provider_received_at=published_at,
            report_type=kind,
            raw_report=f"{kind} {value}C",
            quality_flags=("floored_to_contract_bin",),
        )

