"""Whole-world METAR tail from the NWS hourly cycle files (2026-11-24).

The per-station tgftp lane can only poll ~20-30 stations every 2 s (one
request per station on a free public server), so most stations waited 15-30 s
after publication: measured median 46 s from AWC receipt to our first copy,
while the reference wallet buys a median 127 s after the observation.

``/data/observations/metar/cycles/HHZ.TXT`` collects every METAR of cycle HH
worldwide, appended as NWS receives them, and the server honours byte
``Range`` requests (206). Polling only the bytes added since the last poll
costs one small request per file per second for EVERY station at once.

Each entry is two lines: ``YYYY/MM/DD HH:MM`` then the raw report. The files
are reused every day, so entries are accepted only when their timestamp is
recent; a file that shrank or changed identity is re-read from its tail.

Rows carry the same source name as the per-station feed
(``nws_tgftp_metar``): same server, same raw text, so every existing rule for
that feed applies unchanged -- in particular a bare tgftp copy can never seal a
routine-METAR market or replace AWC's labelled row.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from weather_trader.domain.models import Observation

from .metar_text import decode_temperature_celsius

_STAMP = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}$")
# A cycle file's first read: only its tail, enough for the last few minutes.
_INITIAL_TAIL_BYTES = 96_000


@dataclass
class _FileState:
    offset: int = 0
    pending: str = ""
    stamp: datetime | None = None


class TgftpCycleProvider:
    name = "nws_tgftp_metar"

    def __init__(
        self,
        *,
        base_url: str = "https://tgftp.nws.noaa.gov",
        client: httpx.AsyncClient | None = None,
        max_report_age: timedelta = timedelta(hours=2),
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            # Compression makes the server ignore Range and resend the whole
            # ~2 MB file on every poll (measured on the live server).
            headers={"User-Agent": "weather-trader/0.1", "Accept-Encoding": "identity"},
            timeout=httpx.Timeout(6, read=10),
        )
        self._owns_client = client is None
        self._max_report_age = max_report_age
        self._files: dict[int, _FileState] = {}
        self.request_count = 0
        self.bytes_read = 0
        self.last_error: str | None = None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @staticmethod
    def cycles_to_poll(now: datetime) -> list[int]:
        """Cycle files that can be receiving reports right now.

        A report observed at :45 or later belongs to the NEXT hour's cycle
        (KLGA 0451Z is in 05Z), and late reports keep landing in the previous
        cycle for a while, so the current, next and (early in the hour)
        previous files are tailed.
        """

        hour = now.astimezone(UTC).hour
        cycles = [hour, (hour + 1) % 24]
        if now.minute < 20:
            cycles.append((hour - 1) % 24)
        return cycles

    async def poll(
        self, now: datetime, station_ids: set[str]
    ) -> list[Observation]:
        """New reports for ``station_ids`` since the previous poll."""

        wanted = {station.upper() for station in station_ids}
        observations: list[Observation] = []
        errors = 0
        for cycle in self.cycles_to_poll(now):
            try:
                observations.extend(await self._poll_file(cycle, now, wanted))
            except httpx.HTTPError as exc:
                # One file failing (DNS blip, timeout) must not hide the others;
                # its offset is unchanged, so the next poll resumes from it.
                errors += 1
                self.last_error = type(exc).__name__
        if not errors:
            self.last_error = None
        return observations

    async def _poll_file(
        self, cycle: int, now: datetime, wanted: set[str]
    ) -> list[Observation]:
        state = self._files.setdefault(cycle, _FileState())
        path = f"/data/observations/metar/cycles/{cycle:02d}Z.TXT"
        first_read = state.offset == 0
        start = state.offset
        headers = {
            "Range": f"bytes={start}-" if not first_read else f"bytes=-{_INITIAL_TAIL_BYTES}",
            # Per request: an injected client must not re-enable compression.
            "Accept-Encoding": "identity",
        }
        self.request_count += 1
        response = await self._client.get(path, headers=headers)
        received_at = datetime.now(UTC)
        if response.status_code == 416:
            # Nothing new past our offset -- or the file was rewritten shorter
            # for a new day. Re-tail it next time if it shrank.
            total = _total_size(response.headers.get("content-range"))
            if total is not None and total < state.offset:
                self._files[cycle] = _FileState()
            return []
        if response.status_code not in (200, 206):
            self.last_error = f"tgftp_cycle_http_{response.status_code}"
            return []
        total = _total_size(response.headers.get("content-range"))
        body = response.content
        self.bytes_read += len(body)
        if response.status_code == 200:
            # Server ignored the range and sent the whole file: keep only the
            # part past what we already processed (a shorter file is new).
            if not first_read and len(body) >= state.offset:
                body, first_read = body[state.offset:], False
            else:
                state.pending = ""
                first_read = True
            state.offset = state.offset + len(body) if not first_read else len(body)
        else:
            begin = _range_start(response.headers.get("content-range"))
            if not first_read and begin is not None and begin != start:
                self._files[cycle] = _FileState()
                return []
            state.offset = (begin or 0) + len(body)
            if total is not None and total < state.offset:
                self._files[cycle] = _FileState()
                return []
        text = state.pending + body.decode("ascii", errors="replace")
        if first_read:
            # A tail read starts mid-entry: drop everything before the first
            # complete timestamp line.
            match = re.search(r"(?m)^\d{4}/\d{2}/\d{2} \d{2}:\d{2}$", text)
            text = text[match.start():] if match else ""
        complete, _, state.pending = text.rpartition("\n")
        if not complete:
            state.pending = text
            return []
        return self._parse(complete + "\n", received_at, now, wanted, state)

    def _parse(
        self,
        text: str,
        received_at: datetime,
        now: datetime,
        wanted: set[str],
        state: _FileState,
    ) -> list[Observation]:
        observations: list[Observation] = []
        # NOAA appends the same report several times (once per distribution
        # circuit): OPKC 0430Z showed up 4x in one poll on the live file.
        seen: set[tuple[str, datetime, str]] = set()
        stamp: datetime | None = state.stamp
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if _STAMP.match(line):
                try:
                    stamp = datetime.strptime(line, "%Y/%m/%d %H:%M").replace(tzinfo=UTC)
                except ValueError:
                    stamp = None
                continue
            if stamp is None:
                continue
            report = line.rstrip("=").strip()
            tokens = report.split()
            if not tokens:
                continue
            station = tokens[1] if tokens[0] in {"METAR", "SPECI"} and len(tokens) > 1 else tokens[0]
            if station.upper() not in wanted:
                continue
            if not (now - self._max_report_age <= stamp <= now + timedelta(minutes=10)):
                continue  # yesterday's copy of a reused file, or a bad clock
            identity = (station.upper(), stamp, report)
            if identity in seen:
                continue
            seen.add(identity)
            observation = self._observation(station.upper(), report, stamp, received_at)
            if observation is not None:
                observations.append(observation)
        state.stamp = stamp
        return observations

    def _observation(
        self, station_id: str, raw_report: str, reported_at: datetime, received_at: datetime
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
            # The cycle file exposes no per-report publish time; our receipt
            # (within ~1 s of the append) is the best provider-side bound.
            provider_received_at=received_at,
            temperature_original=temperature,
            original_unit="C",
            temperature_celsius=temperature,
            source=self.name,
            report_type=raw_report.split(maxsplit=1)[0].upper(),
            raw_report=raw_report,
            quality_flags=tuple(flags),
            corrected="correction" in flags,
            hourly_report=True,
        )


def _total_size(content_range: str | None) -> int | None:
    if not content_range or "/" not in content_range:
        return None
    total = content_range.rsplit("/", 1)[1].strip()
    return int(total) if total.isdigit() else None


def _range_start(content_range: str | None) -> int | None:
    match = re.match(r"bytes (\d+)-\d+/", content_range or "")
    return int(match.group(1)) if match else None
