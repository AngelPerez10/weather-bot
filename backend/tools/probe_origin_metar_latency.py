"""Measure how soon each METAR source publishes a report, and compare with the reference.

Research-only: never used as an entry signal and never used for copytrading. The
2026-09-14 measurement showed every NOAA-distributed feed (tgftp, AWC, CheckWX,
IEM, Synoptic, api.weather.gov) publishing ~222 s after the nominal METAR time,
while the reference wallet buys ~60 s after it. This probe answers one question
before any strategy work: does some *other* source (a national origin service,
TWC, Ogimet, ...) deliver the same report early enough to matter, per station?

Two subcommands, both meant to run on the VPS (the latency that counts is the one
seen from where the bot runs):

    # 1) Record the first moment each source shows each report (JSONL, append-only).
    python tools/probe_origin_metar_latency.py probe --hours 12 \
        --out /var/tmp/origin_probe.jsonl \
        --source "redemet=https://example.invalid/metar/{icao}@15"

    # 2) Summarize per source/station, and against the reference's real buys.
    python tools/probe_origin_metar_latency.py analyze /var/tmp/origin_probe.jsonl --ref-api

Built-in sources: ``tgftp`` (baseline), ``awc``, ``ogimet``, plus ``checkwx`` and
``twc`` when their keys are present in the process environment (inject them with
``systemd-run --pipe --property=EnvironmentFile=...``; never print them). Any
extra page that contains raw METAR text can be added with ``--source
NAME=URL_TEMPLATE[@SECONDS]``; ``{icao}`` and ``{begin}`` (UTC ``YYYYmmddHHMM``
three hours ago) are substituted and every METAR/SPECI for the station found in
the body is recorded, so national pages need no dedicated parser to be measured.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
import urllib.request
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any, TextIO

import httpx

REFERENCE_WALLET = "0x6011655c4afb76f36dd1b08a137a1ba73466b31e"
BASELINE_SOURCE = "tgftp"

# The reference's busiest cities (repo sample 2026-09-07..11) and the ICAO each
# market resolves on. Verify against the bot's resolution specs before trusting a
# per-city verdict; override or extend with --station CITY=ICAO.
DEFAULT_STATIONS: dict[str, str] = {
    "Taipei": "RCSS",
    "Ankara": "LTAC",
    "Sao Paulo": "SBGR",
    "Mexico City": "MMMX",
    "Tel Aviv": "LLBG",
    "Manila": "RPLL",
    "Cape Town": "FACT",
    "Lucknow": "VILK",
    "Miami": "KMIA",
    "Karachi": "OPKC",
    "Busan": "RKPK",
    "Wellington": "NZWN",
}

DEFAULT_INTERVALS: dict[str, float] = {
    "tgftp": 3,
    "awc": 10,
    "checkwx": 15,
    "twc": 10,
    # Ogimet throttles aggressive clients; a ban would end the measurement.
    "ogimet": 60,
}
OGIMET_TEMPLATE = "https://www.ogimet.com/cgi-bin/getmetar?icao={icao}&begin={begin}"

CITY_RE = re.compile(r"temperature in (.+?) be ", re.IGNORECASE)


@dataclass(frozen=True)
class Report:
    station: str
    observed_at: datetime
    temperature_c: str | None
    raw: str | None
    provider_published_at: datetime | None = None


Fetcher = Callable[[list[str]], Awaitable[list[Report]]]


def _minute(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(second=0, microsecond=0)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- #
# Raw METAR extraction (generic sources)
# --------------------------------------------------------------------------- #


def _metar_pattern(icao: str) -> re.Pattern[str]:
    # Stops at the report terminator, the next report, or a line break so a page
    # listing many reports yields each one separately.
    return re.compile(
        rf"(?:(?:METAR|SPECI)\s+(?:COR\s+)?)?{re.escape(icao)}\s+(\d{{2}})(\d{{2}})(\d{{2}})Z"
        rf"[^=\n<]*",
    )


_TAF_VALIDITY = re.compile(r"\s\d{4}/\d{4}(?:\s|$)")


def report_time(day: int, hour: int, minute: int, now: datetime) -> datetime | None:
    """Anchor a ``ddhhmmZ`` group to a month, given when it was seen.

    A report is never from the future (beyond clock skew), so a day later than
    today belongs to the previous month.
    """

    year, month = now.year, now.month
    for _ in range(2):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=UTC)
        except ValueError:
            candidate = None
        if candidate is not None and candidate <= now + timedelta(hours=1):
            return candidate
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return None


def extract_metars(body: str, icao: str, now: datetime) -> list[Report]:
    from weather_trader.weather.metar_text import decode_temperature_celsius

    reports: dict[datetime, Report] = {}
    for match in _metar_pattern(icao.upper()).finditer(body):
        # Pages that list METARs often list TAFs too; a forecast's issue time
        # must never be read as an observation.
        if "TAF" in body[max(0, match.start() - 10) : match.start()] or _TAF_VALIDITY.search(
            match.group(0)
        ):
            continue
        observed_at = report_time(
            int(match.group(1)), int(match.group(2)), int(match.group(3)), now
        )
        if observed_at is None:
            continue
        raw = " ".join(match.group(0).split())
        temperature = decode_temperature_celsius(raw)
        # A COR replaces the original for the same minute; keep the last seen.
        reports[observed_at] = Report(
            station=icao.upper(),
            observed_at=observed_at,
            temperature_c=str(temperature) if temperature is not None else None,
            raw=raw,
        )
    return list(reports.values())


def text_source(template: str, client: httpx.AsyncClient, *, concurrency: int = 4) -> Fetcher:
    semaphore = asyncio.Semaphore(concurrency)

    async def fetch_one(icao: str) -> list[Report]:
        now = datetime.now(UTC)
        url = template.format(icao=icao, begin=(now - timedelta(hours=3)).strftime("%Y%m%d%H%M"))
        async with semaphore:
            response = await client.get(url)
        response.raise_for_status()
        return extract_metars(response.text, icao, now)

    async def fetch(stations: list[str]) -> list[Report]:
        results = await asyncio.gather(
            *(fetch_one(icao) for icao in stations), return_exceptions=True
        )
        reports = [r for result in results if isinstance(result, list) for r in result]
        if not reports and any(isinstance(result, BaseException) for result in results):
            raise next(r for r in results if isinstance(r, BaseException))
        return reports

    return fetch


# --------------------------------------------------------------------------- #
# Bot providers (same code paths the runtime uses)
# --------------------------------------------------------------------------- #


def _from_observations(observations: Iterable[Any]) -> list[Report]:
    return [
        Report(
            station=item.station_id.upper(),
            observed_at=item.observed_at,
            temperature_c=str(item.temperature_celsius),
            raw=item.raw_report,
            provider_published_at=item.provider_received_at,
        )
        for item in observations
    ]


def provider_sources(names: set[str]) -> tuple[dict[str, Fetcher], list[Any]]:
    from weather_trader.config import Settings
    from weather_trader.weather import TgftpObservationProvider
    from weather_trader.weather.aviation_weather import AviationWeatherProvider
    from weather_trader.weather.checkwx import CheckWxObservationProvider
    from weather_trader.weather.weather_company import WeatherCompanyObservationProvider

    settings = Settings()
    fetchers: dict[str, Fetcher] = {}
    closers: list[Any] = []

    def wrap(call: Callable[[list[str]], Awaitable[Iterable[Any]]]) -> Fetcher:
        async def fetch(stations: list[str]) -> list[Report]:
            return _from_observations(await call(stations))

        return fetch

    if "tgftp" in names:
        tgftp = TgftpObservationProvider(base_url=str(settings.tgftp_base_url), station_limit=1000)
        fetchers["tgftp"] = wrap(tgftp.latest_observations_for_stations)
        closers.append(tgftp)
    if "awc" in names:
        awc = AviationWeatherProvider()

        async def awc_recent(stations: list[str]) -> list[Any]:
            return await awc.observations_for_stations(stations, hours=2)

        fetchers["awc"] = wrap(awc_recent)
        closers.append(awc)
    if "checkwx" in names and settings.checkwx_api_key is not None:
        checkwx = CheckWxObservationProvider(
            settings.checkwx_api_key.get_secret_value(),
            base_url=str(settings.checkwx_base_url),
            station_limit=1000,
        )
        fetchers["checkwx"] = wrap(checkwx.latest_observations_for_stations)
        closers.append(checkwx)
    if "twc" in names and settings.twc_api_key is not None:
        twc = WeatherCompanyObservationProvider(
            settings.twc_api_key.get_secret_value(), base_url=str(settings.twc_base_url)
        )
        fetchers["twc"] = wrap(twc.latest_observations_for_stations)
        closers.append(twc)
    return fetchers, closers


# --------------------------------------------------------------------------- #
# Probe loop
# --------------------------------------------------------------------------- #


@dataclass
class Recorder:
    out: TextIO
    seen: set[tuple[str, str, datetime]] = field(default_factory=set)
    errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    polls: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def record(
        self, source: str, reports: Iterable[Report], seen_at: datetime, interval: float
    ) -> int:
        new = 0
        for report in reports:
            key = (source, report.station, _minute(report.observed_at))
            if key in self.seen:
                continue
            self.seen.add(key)
            new += 1
            self.out.write(
                json.dumps(
                    {
                        "type": "report",
                        "source": source,
                        "station": report.station,
                        "observed_at": _iso(_minute(report.observed_at)),
                        "first_seen_at": _iso(seen_at),
                        "poll_interval_s": interval,
                        "provider_published_at": _iso(report.provider_published_at),
                        "temperature_c": report.temperature_c,
                        "raw": report.raw,
                    }
                )
                + "\n"
            )
        if new:
            self.out.flush()
        return new


async def poll_source(
    name: str,
    fetch: Fetcher,
    stations: list[str],
    interval: float,
    recorder: Recorder,
    deadline: datetime,
) -> None:
    # The first poll only learns what is already published: those reports were
    # not *first seen* now, so recording them would fake huge delays.
    warm = True
    while datetime.now(UTC) < deadline:
        started = datetime.now(UTC)
        try:
            reports = await fetch(stations)
            recorder.polls[name] += 1
            if warm:
                for report in reports:
                    recorder.seen.add((name, report.station, _minute(report.observed_at)))
                warm = False
            else:
                # Stamped with the poll's start: the report appeared at most one
                # interval earlier, which the analysis prints alongside.
                recorder.record(name, reports, started, interval)
        except Exception as error:  # noqa: BLE001 - keep probing every other source
            recorder.errors[name] += 1
            if recorder.errors[name] in {1, 10, 100, 1000}:
                print(f"[{name}] error #{recorder.errors[name]}: {error!r}", file=sys.stderr)
        elapsed = (datetime.now(UTC) - started).total_seconds()
        await asyncio.sleep(max(0.0, interval - elapsed))


def parse_custom_source(spec: str) -> tuple[str, str, float]:
    name, sep, rest = spec.partition("=")
    if not sep or not name.strip() or "{icao}" not in rest:
        raise argparse.ArgumentTypeError(
            "--source must look like NAME=URL_TEMPLATE[@SECONDS] and contain {icao}"
        )
    template, at, seconds = rest.rpartition("@")
    if at and seconds.replace(".", "", 1).isdigit():
        return name.strip(), template, float(seconds)
    return name.strip(), rest, 15.0


def parse_station(spec: str) -> tuple[str, str]:
    city, sep, icao = spec.partition("=")
    icao = icao.strip().upper()
    if not sep or len(icao) != 4 or not icao.isalnum():
        raise argparse.ArgumentTypeError("--station must look like CITY=ICAO")
    return city.strip(), icao


async def run_probe(args: argparse.Namespace) -> None:
    stations_by_city = dict(DEFAULT_STATIONS)
    stations_by_city.update(dict(args.station or []))
    stations = sorted(set(stations_by_city.values()))
    builtin = set(args.builtin.split(",")) if args.builtin else set()
    fetchers, closers = provider_sources(builtin)
    for missing in sorted(builtin - set(fetchers) - {"ogimet"}):
        print(f"[{missing}] skipped: no credentials or unknown source", file=sys.stderr)

    client = httpx.AsyncClient(
        headers={"User-Agent": "weather-trader-research/1.0 latency-probe"},
        timeout=10,
        follow_redirects=True,
    )
    intervals = dict(DEFAULT_INTERVALS)
    if "ogimet" in builtin:
        fetchers["ogimet"] = text_source(OGIMET_TEMPLATE, client, concurrency=1)
    for name, template, seconds in args.source or []:
        fetchers[name] = text_source(template, client)
        intervals[name] = seconds

    deadline = datetime.now(UTC) + timedelta(hours=args.hours)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(
        f"probing {len(stations)} stations with {sorted(fetchers)} until {deadline:%H:%MZ}"
        f" -> {out_path}",
        file=sys.stderr,
    )
    # One append handle for the whole run; each write is a single short line.
    with out_path.open("a", encoding="utf-8") as handle:  # noqa: ASYNC230
        recorder = Recorder(handle)
        handle.write(
            json.dumps(
                {
                    "type": "start",
                    "at": _iso(datetime.now(UTC)),
                    "stations": stations_by_city,
                    "intervals": {name: intervals.get(name, 15.0) for name in fetchers},
                }
            )
            + "\n"
        )
        try:
            await asyncio.gather(
                *(
                    poll_source(
                        name, fetch, stations, intervals.get(name, 15.0), recorder, deadline
                    )
                    for name, fetch in fetchers.items()
                )
            )
        finally:
            handle.write(
                json.dumps(
                    {
                        "type": "end",
                        "at": _iso(datetime.now(UTC)),
                        "polls": dict(recorder.polls),
                        "errors": dict(recorder.errors),
                    }
                )
                + "\n"
            )
            await client.aclose()
            for closer in closers:
                await closer.aclose()


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Sighting:
    source: str
    station: str
    observed_at: datetime
    first_seen_at: datetime
    interval: float


@dataclass(frozen=True)
class RefBuy:
    at: datetime
    city: str
    title: str
    price: str


def load_probe(
    path: Path,
) -> tuple[list[Sighting], dict[str, str], tuple[datetime, datetime] | None]:
    sightings: list[Sighting] = []
    cities: dict[str, str] = {}
    starts: list[datetime] = []
    ends: list[datetime] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            kind = row.get("type")
            if kind == "start":
                starts.append(_parse_time(row["at"]))
                cities.update(row.get("stations") or {})
            elif kind == "end":
                ends.append(_parse_time(row["at"]))
            elif kind == "report":
                sightings.append(
                    Sighting(
                        source=row["source"],
                        station=row["station"],
                        observed_at=_parse_time(row["observed_at"]),
                        first_seen_at=_parse_time(row["first_seen_at"]),
                        interval=float(row.get("poll_interval_s") or 0),
                    )
                )
    window = None
    if starts:
        last_seen = max((s.first_seen_at for s in sightings), default=max(starts))
        window = (min(starts), max([*ends, last_seen]))
    return sightings, cities, window


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _fmt(values: list[float]) -> str:
    if not values:
        return "-"
    return f"{median(values):7.0f} (p10 {_quantile(values, 0.1):5.0f} / p90 {_quantile(values, 0.9):5.0f})"


def summarize_sources(sightings: list[Sighting]) -> dict[str, dict[str, Any]]:
    """Delay after the nominal time, lead over the baseline, and first-place count."""

    by_report: dict[tuple[str, datetime], dict[str, Sighting]] = defaultdict(dict)
    for item in sightings:
        by_report[(item.station, item.observed_at)][item.source] = item

    summary: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"delays": [], "leads": [], "wins": 0, "reports": 0, "interval": 0.0}
    )
    for per_source in by_report.values():
        fastest = min(item.first_seen_at for item in per_source.values())
        baseline = per_source.get(BASELINE_SOURCE)
        for source, item in per_source.items():
            entry = summary[source]
            entry["reports"] += 1
            entry["interval"] = item.interval
            entry["delays"].append((item.first_seen_at - item.observed_at).total_seconds())
            if item.first_seen_at == fastest:
                entry["wins"] += 1
            if baseline is not None and source != BASELINE_SOURCE:
                entry["leads"].append((baseline.first_seen_at - item.first_seen_at).total_seconds())
    return dict(summary)


def compare_with_reference(
    sightings: list[Sighting],
    buys: list[RefBuy],
    cities: dict[str, str],
    *,
    max_report_age: timedelta = timedelta(minutes=40),
) -> tuple[dict[str, dict[str, Any]], int, list[float]]:
    """For each reference buy, did each source already show the triggering report?

    The triggering report is assumed to be the latest one observed before the buy
    at that city's station. That is a hypothesis (the reference may have reacted
    to an earlier report or to a non-METAR feed); the ref delay distribution
    printed alongside makes a bad match visible.
    """

    reports: dict[str, dict[datetime, dict[str, datetime]]] = defaultdict(lambda: defaultdict(dict))
    for item in sightings:
        reports[item.station][item.observed_at][item.source] = item.first_seen_at

    per_source: dict[str, dict[str, Any]] = defaultdict(lambda: {"ahead": 0, "margins": []})
    matched = 0
    ref_delays: list[float] = []
    for buy in buys:
        station = cities.get(buy.city)
        if station is None:
            continue
        candidates = [
            t for t in reports.get(station, {}) if t <= buy.at and buy.at - t <= max_report_age
        ]
        if not candidates:
            continue
        observed_at = max(candidates)
        matched += 1
        ref_delays.append((buy.at - observed_at).total_seconds())
        for source, first_seen in reports[station][observed_at].items():
            margin = (buy.at - first_seen).total_seconds()
            per_source[source]["margins"].append(margin)
            if margin > 0:
                per_source[source]["ahead"] += 1
    return dict(per_source), matched, ref_delays


def dedupe_buys(buys: Iterable[RefBuy], window: timedelta = timedelta(seconds=90)) -> list[RefBuy]:
    """Several fills of one decision count once: keep the first per market per window."""

    kept: list[RefBuy] = []
    last: dict[str, datetime] = {}
    for buy in sorted(buys, key=lambda item: item.at):
        previous = last.get(buy.title)
        if previous is None or buy.at - previous > window:
            kept.append(buy)
        last[buy.title] = buy.at
    return kept


def _ref_buy(at: datetime, title: str, side: str, price: str) -> RefBuy | None:
    if side.upper() != "BUY":
        return None
    match = CITY_RE.search(title)
    if match is None:
        return None
    return RefBuy(at=at, city=match.group(1).strip(), title=title, price=price)


def load_ref_csv(path: Path) -> list[RefBuy]:
    """Accept the repo's exported activity CSV (Time, Market, Side, Price, ...)."""

    buys: list[RefBuy] = []
    with path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            buy = _ref_buy(
                _parse_time(row["Time"]),
                row.get("Market") or "",
                row.get("Side") or "",
                row.get("Price") or "",
            )
            if buy is not None:
                buys.append(buy)
    return buys


def fetch_ref_api(since: datetime, wallet: str = REFERENCE_WALLET) -> list[RefBuy]:
    buys: list[RefBuy] = []
    offset = 0
    while offset < 5000:  # the public API stops paginating at 5,000 offsets
        url = (
            "https://data-api.polymarket.com/activity"
            f"?user={wallet}&type=TRADE&limit=500&offset={offset}"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "weather-trader-research/1.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            rows = json.load(response)
        if not isinstance(rows, list) or not rows:
            break
        oldest = None
        for row in rows:
            at = datetime.fromtimestamp(int(row.get("timestamp") or 0), UTC)
            oldest = at if oldest is None else min(oldest, at)
            buy = _ref_buy(
                at,
                str(row.get("title") or ""),
                str(row.get("side") or ""),
                str(row.get("price") or ""),
            )
            if buy is not None and buy.at >= since:
                buys.append(buy)
        if oldest is None or oldest < since:
            break
        offset += len(rows)
    return buys


def run_analyze(args: argparse.Namespace) -> None:
    sightings, cities, window = load_probe(Path(args.probe))
    cities.update(dict(args.station or []))
    if not sightings or window is None:
        print("no reports recorded yet")
        return
    hours = (window[1] - window[0]).total_seconds() / 3600
    print(
        f"window {window[0]:%Y-%m-%d %H:%MZ} -> {window[1]:%H:%MZ} ({hours:.1f} h), "
        f"{len(sightings)} first sightings\n"
    )

    summary = summarize_sources(sightings)
    print("Seconds after the nominal METAR time (median, p10/p90); lead = seconds ahead of tgftp")
    print(f"{'source':<14}{'poll':>6}{'reports':>9}{'first':>7}  {'delay':<34}{'lead vs tgftp'}")
    for source, entry in sorted(summary.items(), key=lambda kv: median(kv[1]["delays"])):
        print(
            f"{source:<14}{entry['interval']:>5.0f}s{entry['reports']:>9}{entry['wins']:>7}  "
            f"{_fmt(entry['delays']):<34}{_fmt(entry['leads']) if entry['leads'] else '-'}"
        )

    print("\nMedian delay per station (s)")
    sources = sorted(summary)
    print(f"{'station':<9}" + "".join(f"{s[:10]:>11}" for s in sources))
    per_station: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for item in sightings:
        per_station[item.station][item.source].append(
            (item.first_seen_at - item.observed_at).total_seconds()
        )
    for station in sorted(per_station):
        cells = [per_station[station].get(s) for s in sources]
        print(
            f"{station:<9}" + "".join(f"{median(c):>11.0f}" if c else f"{'-':>11}" for c in cells)
        )

    if not (args.ref_api or args.ref_csv):
        return
    if args.ref_csv:
        buys = load_ref_csv(Path(args.ref_csv))
    else:
        buys = fetch_ref_api(window[0] - timedelta(minutes=5))
    buys = [b for b in dedupe_buys(buys) if window[0] <= b.at <= window[1]]
    per_source, matched, ref_delays = compare_with_reference(sightings, buys, cities)
    unmapped = sorted({b.city for b in buys if b.city not in cities})
    print(f"\nReference buys in window: {len(buys)}; matched to a probed report: {matched}")
    if unmapped:
        print(
            f"  cities without a station mapping (add --station CITY=ICAO): {', '.join(unmapped)}"
        )
    if not matched:
        return
    print(f"  reference buy, seconds after the report's nominal time: {_fmt(ref_delays)}")
    print(
        "  share of matched buys where the source ALREADY had the report; margin = seconds of head start"
    )
    for source, entry in sorted(per_source.items(), key=lambda kv: -kv[1]["ahead"]):
        share = 100 * entry["ahead"] / matched
        print(
            f"  {source:<14}{entry['ahead']:>5}/{matched:<5}({share:5.1f}%)  margin {_fmt(entry['margins'])}"
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    probe = sub.add_parser("probe", help="record first sightings per source")
    probe.add_argument("--out", default="/var/tmp/origin_probe.jsonl")
    probe.add_argument("--hours", type=float, default=12)
    probe.add_argument("--builtin", default="tgftp,awc,checkwx,twc,ogimet")
    probe.add_argument("--source", action="append", type=parse_custom_source)
    probe.add_argument("--station", action="append", type=parse_station)

    analyze = sub.add_parser("analyze", help="summarize a probe file")
    analyze.add_argument("probe")
    analyze.add_argument("--station", action="append", type=parse_station)
    analyze.add_argument("--ref-api", action="store_true", help="fetch reference buys live")
    analyze.add_argument("--ref-csv", help="reference activity CSV exported earlier")

    args = parser.parse_args(argv)
    if args.command == "probe":
        asyncio.run(run_probe(args))
    else:
        run_analyze(args)


if __name__ == "__main__":
    main()
