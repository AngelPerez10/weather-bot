"""Backtest daily-temperature markets settled on AWC METAR (Nov 2026 rules).

    python tools/backtest_weather.py download --start 2026-10-25 --end 2026-11-12
    python tools/backtest_weather.py run

``download`` caches closed events, the settlement METARs (the exact AWC URL each
market names) and every trade print, outside the repository, and resumes where
it stopped. ``run`` first checks that the METAR reconstruction picks the same
winning bin Polymarket paid out, then prices the two triggers in
``weather_trader.backtesting.sealed`` across reaction latencies and price caps.

Research only: no orders, no wallet, nothing copied from other traders.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from weather_trader.weather.metar_settlement import (
    MetarReport,
    daily_extreme,
    parse_metar,
)
from weather_trader.backtesting.sealed import (
    MarketBin,
    TradePrint,
    day_end,
    market_values,
    near_trigger,
    seal_trigger,
    settle_pnl,
    settlement_deadline,
    simulate_fills,
)
from weather_trader.resolution_rules import ResolutionRulesParser
from weather_trader.signals.temperature_market import TemperatureQuestionParser

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com/v2"
IEM = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
RULE_MARKER = "hourly temperature remark"
PAUSE_SECONDS = 0.35

DEFAULT_CACHE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "weather-trader" / "backtest-cache"


# --------------------------------------------------------------------------- io


def _get(client: httpx.Client, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
    delay = 2.0
    for attempt in range(6):
        time.sleep(PAUSE_SECONDS)
        try:
            response = client.get(url, params=params)
        except httpx.HTTPError:
            response = None
        if response is not None and response.status_code < 400:
            return response
        status = response.status_code if response is not None else "network"
        if response is not None and 400 <= response.status_code < 500 and response.status_code != 429:
            response.raise_for_status()
        print(f"  retry {attempt + 1} ({status}) {url}", file=sys.stderr)
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise RuntimeError(f"giving up on {url}")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)


def _is_metar_rule(event: dict[str, Any]) -> bool:
    markets = event.get("markets") or []
    return bool(markets) and all(
        "aviationweather.gov" in (market.get("resolutionSource") or "")
        and RULE_MARKER in (market.get("description") or "")
        for market in markets
    )


def download_events(client: httpx.Client, cache: Path, start: date, end: date) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {
            "tag_slug": "daily-temperature",
            "closed": "true",
            "limit": 200,
            "end_date_min": f"{start.isoformat()}T00:00:00Z",
            "end_date_max": f"{(end + timedelta(days=2)).isoformat()}T00:00:00Z",
        }
        if cursor:
            params["after_cursor"] = cursor
        payload = _get(client, f"{GAMMA}/events/keyset", params).json()
        events.extend(payload.get("events") or [])
        cursor = payload.get("next_cursor")
        if not cursor:
            break
    kept = [event for event in events if _is_metar_rule(event)]
    _write_json(cache / "events.json", kept)
    print(f"events: {len(events)} closed, {len(kept)} on the METAR rule")
    return kept


def _metar_path(cache: Path, url: str) -> Path:
    params = httpx.URL(url).params
    stamp = params.get("date", "x").replace(":", "").replace("-", "")
    return cache / "metar_v2" / f"{params.get('ids', 'x')}_{stamp}_{params.get('hours', 'x')}.txt"


def _fetch_metar_union(client: httpx.Client, url: str) -> list[str]:
    """AWC sometimes serves a truncated window; union repeated reads.

    Every line is a genuine published report, so a union can only restore rows a
    short response dropped -- it cannot invent one.
    """

    seen: dict[str, None] = {}
    counts: list[int] = []
    for _ in range(4):
        lines = [line.strip() for line in _get(client, url).text.splitlines() if line.strip()]
        counts.append(len(lines))
        for line in lines:
            seen.setdefault(line, None)
        if len(counts) >= 2 and counts[-1] == counts[-2] == len(seen):
            break
        time.sleep(1.0)
    return list(seen)


def download_metar(client: httpx.Client, cache: Path, events: list[dict[str, Any]]) -> None:
    urls = sorted({event["markets"][0]["resolutionSource"] for event in events})
    for index, url in enumerate(urls, 1):
        target = _metar_path(cache, url)
        if target.exists():
            continue
        lines = _fetch_metar_union(client, url)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines), encoding="utf-8")
        if index % 50 == 0:
            print(f"  metar {index}/{len(urls)}")


def download_trades(client: httpx.Client, cache: Path, events: list[dict[str, Any]]) -> None:
    pending = [event for event in events if not (cache / "trades" / f"{event['id']}.json").exists()]
    for index in range(0, len(pending), 20):
        batch = pending[index : index + 20]
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"event_id": ",".join(str(event["id"]) for event in batch)}
            if cursor:
                params["cursor"] = cursor
            else:
                params["limit"] = 500
            payload = _get(client, f"{DATA}/trades", params).json()
            rows.extend(payload.get("data") or [])
            cursor = (payload.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
        by_condition: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_condition[row["condition_id"]].append(
                {k: row[k] for k in ("token_id", "side", "price", "size", "timestamp", "proxy_wallet")}
            )
        for event in batch:
            conditions = {market["conditionId"] for market in event["markets"]}
            _write_json(
                cache / "trades" / f"{event['id']}.json",
                {condition: by_condition.get(condition, []) for condition in conditions},
            )
        print(f"  trades {min(index + 20, len(pending))}/{len(pending)} events ({len(rows)} prints)")


# ----------------------------------------------------------------------- model


@dataclass(frozen=True)
class Market:
    event_id: str
    local_date: date
    station: str
    timezone: str
    bin: MarketBin
    yes_token: str
    no_token: str
    winner: str
    question: str


def _int_bound(value: Decimal | None) -> int | None:
    return None if value is None else int(value)


def build_markets(events: list[dict[str, Any]]) -> Iterator[tuple[dict[str, Any], list[Market]]]:
    rules = ResolutionRulesParser(frozenset({"aviationweather.gov"}))
    questions = TemperatureQuestionParser()
    for event in events:
        markets: list[Market] = []
        for raw in event["markets"]:
            parsed = questions.parse(raw["question"])
            if parsed is None:
                continue
            spec = rules.parse(
                market_id=str(raw["id"]),
                question=raw["question"],
                rules=raw.get("description") or "",
                resolution_source=raw.get("resolutionSource"),
            )
            if not spec.timezone or not spec.local_date or not spec.station_id:
                continue
            prices = json.loads(raw.get("outcomePrices") or "[]")
            outcomes = json.loads(raw.get("outcomes") or "[]")
            tokens = json.loads(raw.get("clobTokenIds") or "[]")
            if len(prices) != 2 or len(tokens) != 2 or sorted(prices) != ["0", "1"]:
                continue
            index = {name: position for position, name in enumerate(outcomes)}
            markets.append(
                Market(
                    event_id=str(event["id"]),
                    local_date=spec.local_date,
                    station=spec.station_id,
                    timezone=spec.timezone,
                    bin=MarketBin(_int_bound(parsed.lower), _int_bound(parsed.upper), parsed.kind, parsed.unit),
                    yes_token=tokens[index["Yes"]],
                    no_token=tokens[index["No"]],
                    winner=outcomes[prices.index("1")],
                    question=raw["question"],
                )
            )
        yield event, markets


def load_reports(cache: Path, event: dict[str, Any], reference: datetime) -> list[MetarReport]:
    path = _metar_path(cache, event["markets"][0]["resolutionSource"])
    if not path.exists():
        return []
    lines = list(reversed(path.read_text(encoding="utf-8").splitlines()))
    # Oldest first, and a correction after the report it replaces.
    lines.sort(key=lambda line: " COR " in f" {line} ")
    reports = [parse_metar(line, reference=reference) for line in lines]
    # AWC lists newest first. Two lines can share a time stamp (an original and
    # its COR); the newer-listed one is the report the source shows, so it must
    # come last for qualifying_reports' last-wins rule.
    return [report for report in reports if report is not None]


def load_prints(cache: Path, event_id: str) -> list[TradePrint]:
    path = cache / "trades" / f"{event_id}.json"
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    return [
        TradePrint(
            timestamp=datetime.fromtimestamp(int(row["timestamp"]), UTC),
            token_id=str(row["token_id"]),
            side=row["side"],
            price=Decimal(str(row["price"])),
            size=Decimal(str(row["size"])),
        )
        for rows in payload.values()
        for row in rows
    ]


# ------------------------------------------------------------------------- run


LATENCIES = (30, 60, 120, 222, 300, 600)
SEAL_CAPS = (Decimal("0.95"), Decimal("0.97"), Decimal("0.98"), Decimal("0.99"))
CAPTURES = (Decimal(1), Decimal("0.5"), Decimal("0.25"))
NEAR_HOURS = (10, 12, 14, 16, 18)
NEAR_DISTANCES = (1, 2, 3)
NEAR_FILL_WINDOW_SECONDS = 15 * 60
NEAR_CAPS = (Decimal("0.80"), Decimal("0.90"), Decimal("0.95"))


@dataclass
class Bucket:
    trades: int = 0
    wins: int = 0
    losses: int = 0
    cost: Decimal = Decimal(0)
    pnl: Decimal = Decimal(0)
    competitor_shares: Decimal = Decimal(0)
    worst: Decimal = Decimal(0)
    by_day: dict[date, Decimal] = field(default_factory=dict)

    def add(self, cost: Decimal, pnl: Decimal, competitor: Decimal, day: date) -> None:
        self.by_day[day] = self.by_day.get(day, Decimal(0)) + pnl
        self.trades += 1
        self.cost += cost
        self.pnl += pnl
        self.competitor_shares += competitor
        if pnl >= 0:
            self.wins += 1
        else:
            self.losses += 1
            self.worst = min(self.worst, pnl)


def run(cache: Path, budget: Decimal) -> None:
    events = json.loads((cache / "events.json").read_text(encoding="utf-8"))
    checked = mismatched = no_data = 0
    mismatches: list[str] = []
    buckets: dict[tuple[Any, ...], Bucket] = defaultdict(Bucket)
    days: set[date] = set()
    for event, markets in build_markets(events):
        if not markets:
            continue
        first = markets[0]
        reference = datetime(first.local_date.year, first.local_date.month, first.local_date.day, 12, tzinfo=UTC)
        reports = load_reports(cache, event, reference)
        extreme = daily_extreme(reports, first.timezone, first.local_date, first.bin.kind, first.bin.unit)
        winners = [market for market in markets if market.winner == "Yes"]
        if extreme is None or len(winners) != 1:
            no_data += 1
            continue
        checked += 1
        if not winners[0].bin.contains(extreme):
            mismatched += 1
            mismatches.append(f"{event['slug']}: METAR {extreme} vs paid {winners[0].question[-40:]}")
            continue  # never price an event whose settlement we cannot reproduce
        days.add(first.local_date)
        prints = load_prints(cache, first.event_id)
        values = market_values(reports, first.timezone, first.local_date, first.bin.unit)
        end = day_end(first.timezone, first.local_date)
        until = settlement_deadline(first.timezone, first.local_date)
        for market in markets:
            seal = seal_trigger(values, market.bin, end)
            if seal is not None:
                token = market.yes_token if seal.outcome == "Yes" else market.no_token
                for latency in LATENCIES:
                    for cap in SEAL_CAPS:
                        for capture in CAPTURES:
                            for mode in ("taker", "maker"):
                                fill = simulate_fills(
                                    prints, token_id=token, available_at=seal.at + timedelta(seconds=latency),
                                    trigger_at=seal.at, until=until, max_price=cap, budget=budget,
                                    capture=capture, mode=mode,
                                )
                                if fill.shares > 0:
                                    buckets[("seal", seal.kind, mode, latency, cap, capture)].add(
                                        fill.cost + fill.fees,
                                        settle_pnl(fill, bought=seal.outcome, winner=market.winner),
                                        fill.competitor_shares_before,
                                        market.local_date,
                                    )
            for hour in NEAR_HOURS:
                for distance in NEAR_DISTANCES:
                    near = near_trigger(values, market.bin, market.timezone, min_local_hour=hour, distance=distance)
                    if near is None:
                        continue
                    for cap in NEAR_CAPS:
                        for mode in ("taker", "maker"):
                            fill = simulate_fills(
                                prints, token_id=market.no_token, available_at=near.at + timedelta(seconds=120),
                                # Decide now, fill now: later prints exist partly *because*
                                # the outcome became clearer, so an open-ended window would
                                # leak the future into the fill size.
                                trigger_at=near.at,
                                until=min(until, near.at + timedelta(seconds=120 + NEAR_FILL_WINDOW_SECONDS)),
                                max_price=cap, budget=budget,
                                capture=Decimal("0.5"), mode=mode,
                            )
                            if fill.shares > 0:
                                buckets[("near", market.bin.kind, mode, hour, distance, cap)].add(
                                    fill.cost + fill.fees,
                                    settle_pnl(fill, bought="No", winner=market.winner),
                                    fill.competitor_shares_before,
                                    market.local_date,
                                )
    total = checked + no_data
    print(f"\nEvents: {total}  reproduced: {checked - mismatched}/{checked}  mismatched: {mismatched}  no METAR/winner: {no_data}")
    for line in mismatches[:15]:
        print("  mismatch", line)
    n_days = max(len(days), 1)
    print(f"Days covered: {n_days}  budget per market: ${budget}\n")
    out = cache / "results.csv"
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["key", "trades", "wins", "losses", "cost", "pnl", "pnl_per_day", "roi", "worst", "competitor_shares"])
        for key, bucket in sorted(buckets.items(), key=lambda item: str(item[0])):
            roi = bucket.pnl / bucket.cost if bucket.cost else Decimal(0)
            writer.writerow(["|".join(map(str, key)), bucket.trades, bucket.wins, bucket.losses,
                             f"{bucket.cost:.2f}", f"{bucket.pnl:.2f}", f"{bucket.pnl / n_days:.2f}",
                             f"{roi:.4f}", f"{bucket.worst:.2f}", f"{bucket.competitor_shares:.0f}"])
    _print_summary(buckets, n_days)
    print(f"\nFull grid: {out}")


def _fmt(bucket: Bucket, n_days: int) -> str:
    roi = bucket.pnl / bucket.cost * 100 if bucket.cost else Decimal(0)
    return (f"{bucket.trades:5d} ops {bucket.wins:4d}-{bucket.losses:<3d} "
            f"invertido ${bucket.cost:9.2f}  pnl ${bucket.pnl:8.2f}  ${bucket.pnl / n_days:7.2f}/día  "
            f"roi {roi:5.2f}%  peor ${bucket.worst:6.2f}")


def _print_summary(buckets: dict[tuple[Any, ...], Bucket], n_days: int) -> None:
    print("== SELLADO (el clima ya decidió): $/día disponible vs latencia, captura 50% ==")
    for kind in ("intraday_seal", "end_of_day_seal"):
        for mode in ("taker", "maker"):
            print(f"-- {kind} / {mode}")
            for latency in LATENCIES:
                for cap in SEAL_CAPS:
                    bucket = buckets.get(("seal", kind, mode, latency, cap, Decimal("0.5")))
                    if bucket:
                        print(f"  L={latency:>3}s cap {cap}: {_fmt(bucket, n_days)}")
    print("\n== CASI SEGURO (sin pronóstico): No en bins a ≥D grados, después de hora H, latencia 120s, compra sólo en los 15 min siguientes, captura 50% ==")
    ordered = sorted({day for bucket in buckets.values() for day in bucket.by_day})
    split = ordered[len(ordered) // 2] if ordered else None
    print(f"   ordenadas por la 1a mitad (< {split}); 'prueba' = 2a mitad, que no se usó para elegir")
    rows = [(key, bucket) for key, bucket in buckets.items() if key[0] == "near"]

    def half(bucket: Bucket, second: bool) -> Decimal:
        return sum(
            (pnl for day, pnl in bucket.by_day.items() if split is not None and (day >= split) == second),
            Decimal(0),
        )

    rows.sort(key=lambda item: half(item[1], False), reverse=True)
    for key, bucket in rows[:20]:
        _, kind, mode, hour, distance, cap = key
        print(
            f"  {kind:7} {mode:5} H≥{hour:>2} D≥{distance} cap {cap}: {_fmt(bucket, n_days)}"
            f"  | 1a ${half(bucket, False):8.2f}  prueba ${half(bucket, True):8.2f}"
            f"  días+ {sum(1 for v in bucket.by_day.values() if v > 0)}/{len(bucket.by_day)}"
        )


def main() -> int:
    # The report prints characters like "≥"; a Windows console defaults to cp1252
    # and would crash after all the work is done.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="backtest_weather")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    sub = parser.add_subparsers(dest="command", required=True)
    download = sub.add_parser("download")
    download.add_argument("--start", type=date.fromisoformat, required=True)
    download.add_argument("--end", type=date.fromisoformat, required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--budget", type=Decimal, default=Decimal(50))
    args = parser.parse_args()
    if args.command == "download":
        headers = {"Accept-Encoding": "gzip", "User-Agent": "weather-backtest/0.1"}
        with httpx.Client(timeout=60, headers=headers, follow_redirects=True) as client:
            events = download_events(client, args.cache, args.start, args.end)
            download_metar(client, args.cache, events)
            download_trades(client, args.cache, events)
        return 0
    run(args.cache, args.budget)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
