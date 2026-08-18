from __future__ import annotations

import argparse
import asyncio
import json

import uvicorn

from weather_trader.config import get_settings
from weather_trader.database import Database, DiscoveryRepository
from weather_trader.discovery.gamma import GammaClient
from weather_trader.discovery.service import MarketDiscoveryService
from weather_trader.resolution_rules import ResolutionRulesParser


async def discover(*, persist: bool) -> int:
    settings = get_settings()
    client = GammaClient(
        str(settings.gamma_base_url),
        settings.http_timeout_seconds,
        tag_slug=settings.gamma_tag_slug,
    )
    try:
        events = [event async for event in client.iter_active_events()]
    finally:
        await client.aclose()
    rows = MarketDiscoveryService(
        ResolutionRulesParser(settings.allowed_resolution_hosts)
    ).parse_events(events)
    if persist:
        database = Database(settings.database_url)
        try:
            await DiscoveryRepository(database.sessions).upsert(rows)
        finally:
            await database.close()
    print(json.dumps([market.model_dump(mode="json") for market, _ in rows], indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="weather-trader")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("api")
    discover_parser = subparsers.add_parser("discover")
    discover_parser.add_argument("--persist", action="store_true")
    args = parser.parse_args()
    if args.command == "discover":
        return asyncio.run(discover(persist=args.persist))
    settings = get_settings()
    uvicorn.run(
        "weather_trader.api.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
