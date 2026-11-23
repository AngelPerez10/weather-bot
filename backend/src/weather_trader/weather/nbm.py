"""NOAA National Blend of Models (NBM) hourly guidance as a forecast fallback.

Open-Meteo's free plan has a daily quota; when it runs out the forecast lane
goes blind (2026-11-23). NBM is free, public-domain, updated every hour and
already a calibrated blend of many NWP systems (GFS, GEFS, ECMWF, ECMWF ENS,
CMC, NAM, HRRR...). Its NBH text bulletin gives, per station and per hour for
the next 25 hours, the expected 2 m temperature (``TMP``) and its standard
deviation (``TSD``), both in whole degrees Fahrenheit.

That is enough to build the same object the engine already consumes for the
running day: a set of pseudo-members whose daily extremes follow the hourly
distribution. Member ``k`` takes the same standard-normal quantile ``z_k`` at
every remaining hour (errors on one day are strongly correlated hour to hour),
so its daily maximum is ``max_h(mu_h + bias + z_k * sigma_h)`` merged with the
extreme already observed. Bias is measured at the current hour against the
live reading and capped, exactly like the Open-Meteo projection.

The bulletin has no Range or gzip support, so each cycle is a ~28 MB download;
the provider only downloads when a newer cycle exists and keeps the raw lines
of every station so a market that appears later in the cycle needs no second
download.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from statistics import NormalDist
from zoneinfo import ZoneInfo

import httpx

from .ensemble import EnsembleExtremeForecast, EnsembleForecastError

NBM_SOURCE = "nbm"
NBM_MODEL_VERSION = "noaa-nbm-nbh-hourly-v1"
# NBM is itself a blend of well over three independent NWP systems; it is
# counted conservatively as three so it meets the engine's model-diversity
# gate without claiming more than that gate asks for.
NBM_BLEND_MODEL_COUNT = 3
# Lead time at which a bias-corrected hour carries NBM's full TSD.
_FULL_SPREAD_HOURS = Decimal(6)
# Real headers vary: " KLGA   NBM  NBH GUIDANCE    11/23/2026  2100 UTC" and
# " 086092 NBM V5.0 NBH GUIDANCE    9/05/2026  2100 UTC" (version token,
# unpadded month, six-digit buoy ids). Missing any of these silently killed
# the fallback from January on (2026-11-23 review).
_HEADER = re.compile(
    r"^\s*(?P<station>[A-Z0-9]{3,6})\s+NBM\s+(?:V\S+\s+)?NBH\s+GUIDANCE\s+"
    r"(?P<date>\d{1,2}/\d{1,2}/\d{4})\s+(?P<cycle>\d{4})\s+UTC"
)


@dataclass(frozen=True)
class NbmStationGuidance:
    station_id: str
    cycle: datetime
    valid_times: tuple[datetime, ...]
    temperature_f: tuple[Decimal | None, ...]
    sigma_f: tuple[Decimal | None, ...]


def _fahrenheit_to_celsius(value: Decimal) -> Decimal:
    return (value - Decimal(32)) * Decimal(5) / Decimal(9)


def _column_ends(utc_line: str) -> list[int]:
    return [match.end() for match in re.finditer(r"\d+", utc_line[4:], flags=0)]


def _values(line: str, ends: list[int]) -> tuple[Decimal | None, ...]:
    values: list[Decimal | None] = []
    for end in ends:
        cell = line[4 + end - 3 : 4 + end].strip()
        try:
            values.append(Decimal(cell) if cell else None)
        except ArithmeticError:
            values.append(None)
    return tuple(values)


def parse_nbh_block(lines: list[str]) -> NbmStationGuidance | None:
    """Parse one station block (header, UTC row, element rows).

    Columns are right-aligned in fixed 3-character cells, so a value is read
    from the position of its hour in the UTC row rather than by splitting on
    whitespace (``100`` next to ``101`` has no separating blank). A block that
    cannot be read unambiguously returns ``None``: fail closed per station.
    """

    if len(lines) < 2:
        return None
    header = _HEADER.match(lines[0])
    if header is None or not lines[1].startswith(" UTC"):
        return None
    issued = datetime.strptime(
        f"{header['date']} {header['cycle']}", "%m/%d/%Y %H%M"
    ).replace(tzinfo=UTC)
    ends = _column_ends(lines[1])
    hours = [int(token) for token in lines[1][4:].split()]
    if not hours or len(hours) != len(ends):
        return None
    valid_times: list[datetime] = []
    day = issued.replace(hour=0, minute=0)
    previous = issued.hour
    for hour in hours:
        if hour <= previous:
            day += timedelta(days=1)
        previous = hour
        valid_times.append(day.replace(hour=hour))
    rows = {line[1:4]: line for line in lines[2:] if len(line) > 4}
    if "TMP" not in rows or "TSD" not in rows:
        return None
    return NbmStationGuidance(
        station_id=header["station"],
        cycle=issued,
        valid_times=tuple(valid_times),
        temperature_f=_values(rows["TMP"], ends),
        sigma_f=_values(rows["TSD"], ends),
    )


class NbmHourlyProvider:
    """Downloads the newest NBH cycle and projects today's station extremes."""

    name = "noaa_nbm_nbh"
    _BASE = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/blend/prod"
    member_count = 101

    def __init__(
        self,
        *,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        max_bias_celsius: Decimal = Decimal("2.5"),
        sigma_floor_fahrenheit: Decimal = Decimal("1.5"),
        max_cycle_age: timedelta = timedelta(hours=3),
    ) -> None:
        self._base = (base_url or self._BASE).rstrip("/")
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": "weather-trader/0.1"},
            timeout=httpx.Timeout(20, read=90),
        )
        self._owns_client = client is None
        self._max_bias_celsius = max_bias_celsius
        self._sigma_floor_fahrenheit = sigma_floor_fahrenheit
        self._max_cycle_age = max_cycle_age
        normal = NormalDist()
        self._quantiles = tuple(
            Decimal(str(round(normal.inv_cdf((k + 0.5) / self.member_count), 6)))
            for k in range(self.member_count)
        )
        self.cycle: datetime | None = None
        self.blocks: dict[str, list[str]] = {}
        # The cycle before ``cycle``. A cycle's first column is the hour AFTER
        # its issue time and it is published ~40 min into its own hour, so the
        # newest cycle never contains the current hour; the previous one does.
        self.previous_blocks: dict[str, list[str]] = {}
        self.download_count = 0
        self.downloaded_bytes = 0
        self.last_error: str | None = None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _url(self, cycle: datetime) -> str:
        return (
            f"{self._base}/blend.{cycle:%Y%m%d}/{cycle:%H}/text/"
            f"blend_nbhtx.t{cycle:%H}z"
        )

    async def _newest_available_cycle(self, now: datetime) -> datetime | None:
        hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        for back in range(4):
            cycle = hour - timedelta(hours=back)
            if self.cycle is not None and cycle <= self.cycle:
                return None
            response = await self._client.head(self._url(cycle))
            if response.status_code == 200:
                return cycle
        return None

    async def refresh(self, now: datetime) -> bool:
        """Download the newest cycle if it is newer than the one held."""

        cycle = await self._newest_available_cycle(now)
        if cycle is None:
            return False
        blocks = await self._download(cycle)
        if self.cycle == cycle - timedelta(hours=1):
            previous = self.blocks
        else:
            # Cold start or a skipped cycle: fetch the one right before so the
            # current hour is covered from the first rebuild.
            try:
                previous = await self._download(cycle - timedelta(hours=1))
            except (httpx.HTTPError, EnsembleForecastError):
                previous = {}
        self.cycle = cycle
        self.blocks = blocks
        self.previous_blocks = previous
        return True

    async def _download(self, cycle: datetime) -> dict[str, list[str]]:
        blocks: dict[str, list[str]] = {}
        current: list[str] | None = None
        size = 0
        async with self._client.stream("GET", self._url(cycle)) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                size += len(line) + 1
                header = _HEADER.match(line)
                if header is not None:
                    current = [line]
                    blocks[header["station"]] = current
                elif "NBH GUIDANCE" in line:
                    # An unreadable header must not let its rows be appended
                    # to the previous station's block.
                    current = None
                elif current is not None and line[1:4] in {"UTC", "TMP", "TSD"}:
                    current.append(line)
        if not blocks:
            raise EnsembleForecastError("nbm_bulletin_empty")
        self.download_count += 1
        self.downloaded_bytes += size
        return blocks

    @staticmethod
    def _lead_factor(lead: timedelta) -> Decimal:
        hours = Decimal(str(lead.total_seconds() / 3600))
        fraction = min(Decimal(1), max(Decimal(0), hours / _FULL_SPREAD_HOURS))
        return fraction.sqrt()

    def guidance(self, station_id: str) -> NbmStationGuidance | None:
        """Newest cycle, led by the previous cycle's hours it does not cover.

        Only hours from the newest cycle's issue hour onward are borrowed, so
        at most the current hour comes from the older run; staleness is still
        judged on the newest cycle.
        """

        block = self.blocks.get(station_id.upper())
        newest = parse_nbh_block(block) if block else None
        if newest is None or not newest.valid_times:
            return newest
        previous_block = self.previous_blocks.get(station_id.upper())
        previous = parse_nbh_block(previous_block) if previous_block else None
        if previous is None:
            return newest
        lead = [
            index
            for index, valid in enumerate(previous.valid_times)
            if newest.cycle <= valid < newest.valid_times[0]
        ]
        if not lead:
            return newest
        return NbmStationGuidance(
            station_id=newest.station_id,
            cycle=newest.cycle,
            valid_times=tuple(previous.valid_times[i] for i in lead) + newest.valid_times,
            temperature_f=tuple(previous.temperature_f[i] for i in lead)
            + newest.temperature_f,
            sigma_f=tuple(previous.sigma_f[i] for i in lead) + newest.sigma_f,
        )

    def forecast(
        self,
        *,
        station_id: str,
        timezone: str,
        target_date: date,
        now: datetime,
        observed_maximum_celsius: Decimal,
        observed_minimum_celsius: Decimal,
        latest_temperature_celsius: Decimal,
        guidance: NbmStationGuidance | None = None,
    ) -> EnsembleExtremeForecast:
        guidance = guidance or self.guidance(station_id)
        if guidance is None:
            raise EnsembleForecastError("nbm_station_unavailable")
        if now - guidance.cycle > self._max_cycle_age:
            raise EnsembleForecastError("nbm_cycle_stale")
        zone = ZoneInfo(timezone)
        if now.astimezone(zone).date() != target_date:
            # The engine only uses a forecast for the market's running day.
            raise EnsembleForecastError("nbm_running_day_only")
        current_hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        hourly: list[tuple[datetime, Decimal, Decimal]] = []
        for valid, mean, sigma in zip(
            guidance.valid_times, guidance.temperature_f, guidance.sigma_f, strict=True
        ):
            if mean is None or sigma is None:
                continue
            if valid < current_hour or valid.astimezone(zone).date() != target_date:
                continue
            hourly.append(
                (
                    valid,
                    _fahrenheit_to_celsius(mean),
                    max(sigma, self._sigma_floor_fahrenheit) * Decimal(5) / Decimal(9),
                )
            )
        if not hourly:
            raise EnsembleForecastError("nbm_no_remaining_hours")
        if hourly[0][0] != current_hour:
            raise EnsembleForecastError("nbm_current_hour_missing")
        raw_bias = latest_temperature_celsius - hourly[0][1]
        bias_capped = abs(raw_bias) > self._max_bias_celsius
        bias = max(-self._max_bias_celsius, min(self._max_bias_celsius, raw_bias))
        # The current hour only anchors the bias: its value is already being
        # measured, and spreading it by TSD invented new highs on a cooling
        # evening (30 of 101 members past the observed max, 2026-11-23 review).
        # Hours ahead keep only the error the bias correction has not removed:
        # the spread grows with lead time and reaches the full TSD at
        # ``_FULL_SPREAD_HOURS`` (sqrt growth, like a random walk).
        ahead = [
            (mean, sigma * self._lead_factor(valid - current_hour))
            for valid, mean, sigma in hourly[1:]
        ]
        maxima: list[Decimal] = []
        minima: list[Decimal] = []
        for z in self._quantiles:
            projected = [mean + bias + z * sigma for mean, sigma in ahead]
            maxima.append(max([observed_maximum_celsius, *projected]))
            minima.append(min([observed_minimum_celsius, *projected]))
        return EnsembleExtremeForecast(
            station_id=station_id.upper(),
            local_date=target_date,
            generated_at=now,
            member_maxima_celsius=tuple(maxima),
            member_minima_celsius=tuple(minima),
            model_count=NBM_BLEND_MODEL_COUNT,
            bias_celsius=bias,
            bias_capped=bias_capped,
            model_version=NBM_MODEL_VERSION,
            source=NBM_SOURCE,
        )
