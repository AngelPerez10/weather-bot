"""Exercise one anonymous market socket with the local catalogue, never any orders."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from time import perf_counter

import httpx

from weather_trader.market_data import MarketWebSocketClient


def active_tokens() -> list[str]:
    response = httpx.get("http://127.0.0.1:8080/v1/markets", timeout=10, trust_env=False)
    response.raise_for_status()
    current = datetime.now(UTC)
    tokens = set()
    for market in response.json():
        spec = market.get("resolution_spec") or {}
        start = spec.get("observation_window_start")
        end = spec.get("observation_window_end")
        if not start or not end:
            continue
        if datetime.fromisoformat(start) <= current < datetime.fromisoformat(end):
            tokens.update(t["token_id"] for t in market["outcomes"] if t["token_id"].isdecimal())
    return sorted(tokens)


async def _ready(client: MarketWebSocketClient, task: asyncio.Task[None]) -> None:
    """Wait for this client's initial or replacement dump, without masking reconnects."""
    async with asyncio.timeout(12):
        while client.subscriptions.waiting or not client.connected:
            if task.done():
                await task
                raise ConnectionError("Stream stopped")
            if client.reconnect_count:
                raise ConnectionError("Stream reconnected")
            await client.wait_for_update(client.update_version, timeout=0.25)


async def check(tokens: list[str], count: int, changes: int, settle_seconds: int) -> int:
    previous = tokens[:count]
    added = tokens[count : count + changes]
    if len(added) != changes:
        raise ValueError("Not enough active catalogue tokens")
    client = MarketWebSocketClient()
    client.follow(tuple(previous))
    stop = asyncio.Event()
    result: dict[str, int | str | None] = {
        "initial": count,
        "replace": changes,
        "settle_seconds": settle_seconds,
    }
    task = asyncio.create_task(client.run(previous, stop))
    phase = "initial"
    code = 0
    try:
        await _ready(client, task)
        result["received"] = sum(book.synchronized for book in client.books.values())
        phase = "replace"
        started = perf_counter()
        client.follow((*previous[changes:], *added))
        await _ready(client, task)
        result["new_snapshots"] = sum(client.books[key].synchronized for key in added)
        result["ms"] = round((perf_counter() - started) * 1000)
        phase = "verify"
        await asyncio.sleep(settle_seconds)
        await _ready(client, task)
        if client.reconnect_count or not all(book.synchronized for book in client.books.values()):
            raise ConnectionError("Unexpected connection change")
        result["status"] = "ok"
    except (TimeoutError, ValueError, OSError) as exc:
        result.update(status=type(exc).__name__, phase=phase)
        code = 1
    finally:
        result.update(
            disconnect=client.last_disconnect,
            reconnects=client.reconnect_count,
            changes=client.subscriptions.added,
            waiting=len(client.subscriptions.waiting),
            repairs=client.subscriptions.rebuilt,
        )
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--replace", type=int, default=16)
    parser.add_argument("--settle-seconds", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.replace < args.count <= 400 or not 0 <= args.settle_seconds <= 30:
        parser.error("Require 1 <= replace < count <= 400, settle-seconds from 0 to 30")
    raise SystemExit(
        asyncio.run(check(active_tokens(), args.count, args.replace, args.settle_seconds))
    )
