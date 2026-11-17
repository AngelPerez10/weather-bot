"""Does the bot cover every country/city Polymarket lists? Read-only audit.

Compares what Polymarket's Gamma API lists as active daily-temperature events
with what the bot discovered, then shows, per city, whether it has a station,
fresh observations and an evaluated market today. Nothing here places or
changes an order.

Usage (from backend/):
    $env:PYTHONPATH = "src"
    .venv\\Scripts\\python tools\\coverage_audit.py [--api http://127.0.0.1:8080]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

GAMMA = "https://gamma-api.polymarket.com"
TEMPERATURE = re.compile(r"(highest|lowest|maximum|minimum)\s+temperature", re.IGNORECASE)
CITY = re.compile(r"^(?:highest|lowest)\s+temperature\s+in\s+(.+?)(?:\s+on\s+.*)?$", re.IGNORECASE)
STALE_AFTER = timedelta(hours=3)


def local_get(api: str, path: str) -> object:
    with urllib.request.urlopen(f"{api}{path}", timeout=30) as response:
        return json.load(response)


def gamma_events() -> dict[str, dict[str, object]]:
    events: dict[str, dict[str, object]] = {}
    with httpx.Client(base_url=GAMMA, timeout=30) as client:
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {
                "active": "true",
                "closed": "false",
                "limit": 500,
                "tag_slug": "weather",
            }
            if cursor:
                params["after_cursor"] = cursor
            response = client.get("/events/keyset", params=params)
            response.raise_for_status()
            payload = response.json()
            batch = payload.get("events") or []
            for event in batch:
                if TEMPERATURE.search(str(event.get("title") or "")):
                    events[str(event["id"])] = event
            cursor = payload.get("next_cursor")
            if not batch or not cursor:
                return events


def city_of(title: str) -> str:
    match = CITY.match(title.strip())
    return match.group(1).strip() if match else title


def latest_observations() -> dict[str, datetime]:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return {}
    path = Path(base) / "weather-trader" / "weather-cache.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    latest: dict[str, datetime] = {}
    for row in data.get("observations", []):
        try:
            moment = datetime.fromisoformat(str(row["observed_at"]))
        except (KeyError, ValueError):
            continue
        station = str(row.get("station_id", "")).upper()
        if station and (station not in latest or moment > latest[station]):
            latest[station] = moment
    return latest


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:8080")
    args = parser.parse_args()
    now = datetime.now(UTC)

    listed = gamma_events()
    listed_cities = defaultdict(int)
    for event in listed.values():
        listed_cities[city_of(str(event.get("title")))] += 1

    markets: dict[str, dict[str, object]] = {}
    for offset in (-1, 0, 1, 2):
        day = (now.date() + timedelta(days=offset)).isoformat()
        payload = local_get(args.api, f"/v1/markets?local_date={day}")
        if isinstance(payload, list):
            for market in payload:
                markets[str(market["market_id"])] = market
    discovered_events = {str(m.get("event_id")) for m in markets.values()}
    health = local_get(args.api, "/healthz")
    disc = health.get("discovery", {}) if isinstance(health, dict) else {}

    print("# Cobertura de ciudades y países")
    print(
        f"Polymarket lista {len(listed)} eventos de temperatura en {len(listed_cities)} ciudades; "
        f"el bot descubre {len(discovered_events & set(listed))}."
    )
    missing = [e for key, e in listed.items() if key not in discovered_events]
    if missing:
        names = sorted({city_of(str(e.get("title"))) for e in missing})
        print(f"No descubiertos ({len(missing)} eventos): {', '.join(names)}")
        print("  (revisa si son eventos viejos que Gamma sigue marcando activos)")
    else:
        print("No falta ningún evento: el descubrimiento es completo.")

    per_city: dict[str, dict[str, object]] = defaultdict(
        lambda: {"markets": 0, "today": 0, "stations": set(), "reasons": set(), "tz": None}
    )
    for market in markets.values():
        spec = market.get("resolution_spec") or {}
        if not isinstance(spec, dict):
            continue
        city = str(spec.get("city") or city_of(str(market.get("question"))))
        row = per_city[city]
        row["markets"] = int(str(row["markets"])) + 1
        station = str(spec.get("station_id") or "")
        if station:
            assert isinstance(row["stations"], set)
            row["stations"].add(station)
        else:
            assert isinstance(row["reasons"], set)
            for reason in market.get("no_trade_reasons") or []:
                if reason != "market_restricted":
                    row["reasons"].add(str(reason))
        row["tz"] = spec.get("timezone") or row["tz"]
        try:
            today = now.astimezone(ZoneInfo(str(spec["timezone"]))).date().isoformat()
        except (KeyError, ValueError):
            today = None
        if station and spec.get("local_date") == today:
            row["today"] = int(str(row["today"])) + 1

    seen_obs = latest_observations()
    print(f"\n## Por ciudad ({len(per_city)} con mercados descubiertos)")
    print(f"  {'ciudad':<24}{'mercados':>9}{'hoy':>5}  {'estación':<10}{'última obs':>12}  nota")
    problems: list[str] = []
    for city, row in sorted(per_city.items()):
        stations = sorted(row["stations"]) if isinstance(row["stations"], set) else []
        note = ""
        age = ""
        if not stations:
            reasons = ", ".join(sorted(row["reasons"])) if isinstance(row["reasons"], set) else ""
            note = f"SIN ESTACIÓN ({reasons or 'sin detalle'})"
            problems.append(f"{city}: sin estación/regla soportada")
        else:
            moment = max((seen_obs[s] for s in stations if s in seen_obs), default=None)
            if moment is None:
                note = "sin observaciones en caché"
                problems.append(f"{city}: sin observaciones")
            else:
                delta = now - moment
                age = f"{int(delta.total_seconds() // 60)} min"
                if delta > STALE_AFTER:
                    note = "observación vieja"
        print(
            f"  {city[:23]:<24}{int(str(row['markets'])):>9}{int(str(row['today'])):>5}  "
            f"{','.join(stations)[:9]:<10}{age:>12}  {note}"
        )

    print("\n## Estado del motor")
    for key in (
        "paper_discovered_market_count",
        "paper_prepared_market_count",
        "paper_candidate_count",
        "paper_station_count",
        "paper_weather_station_count",
        "paper_forecast_station_count",
        "paper_blind_station_count",
    ):
        print(f"  {key}: {disc.get(key)}")
    print(
        f"  señales visibles en la API: {len(local_get(args.api, '/v1/paper/signals'))} "
        "(es sólo una muestra de las recientes; el motor evalúa todos los mercados preparados)"
    )
    print("\n## Resumen")
    if problems:
        for line in problems:
            print(f"  - {line}")
    else:
        print("  Todas las ciudades descubiertas tienen estación y observaciones.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
