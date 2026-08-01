from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from snipe_bot.config import Settings
from snipe_bot.universe import MarketCategory, classify_market

MAX_MARKET_PAGES = 3
MARKETS_PAGE_LIMIT = 100


@dataclass
class MarketCandidate:
    condition_id: str
    token_id: str
    outcome: str
    title: str
    slug: str
    event_slug: str
    category: MarketCategory


def _parse_json_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    if isinstance(value, list):
        return value
    return []


def parse_outcome_tokens(market: dict[str, Any]) -> list[tuple[str, str]]:
    tokens = market.get("tokens")
    if isinstance(tokens, list) and tokens:
        pairs: list[tuple[str, str]] = []
        for token in tokens:
            if not isinstance(token, dict):
                continue
            outcome = token.get("outcome")
            token_id = token.get("token_id") or token.get("tokenId")
            if outcome and token_id:
                pairs.append((str(outcome), str(token_id)))
        if pairs:
            return pairs

    outcomes = _parse_json_list(market.get("outcomes"))
    token_ids = _parse_json_list(market.get("clobTokenIds"))
    if not outcomes or not token_ids or len(outcomes) != len(token_ids):
        return []

    return [(str(outcome), str(token_id)) for outcome, token_id in zip(outcomes, token_ids)]


def _event_slug(market: dict[str, Any]) -> str:
    events = market.get("events")
    if isinstance(events, list) and events:
        first = events[0]
        if isinstance(first, dict) and first.get("slug"):
            return str(first["slug"])
    return str(market.get("slug") or "")


def _market_title(market: dict[str, Any]) -> str:
    return str(market.get("question") or market.get("title") or "")


def market_to_candidates(market: dict[str, Any]) -> list[MarketCandidate]:
    title = _market_title(market)
    slug = str(market.get("slug") or "")
    event_slug = _event_slug(market)
    category = classify_market(title, slug, event_slug)
    if category == "reject":
        return []

    condition_id = str(market.get("conditionId") or market.get("condition_id") or "")
    if not condition_id:
        return []

    candidates: list[MarketCandidate] = []
    for outcome, token_id in parse_outcome_tokens(market):
        candidates.append(
            MarketCandidate(
                condition_id=condition_id,
                token_id=token_id,
                outcome=outcome,
                title=title,
                slug=slug,
                event_slug=event_slug,
                category=category,
            )
        )
    return candidates


def parse_resolution_from_market(market: dict[str, Any]) -> dict[str, Any] | None:
    if "closed" not in market:
        return None

    outcomes = _parse_json_list(market.get("outcomes"))
    prices = _parse_json_list(market.get("outcomePrices"))
    if not outcomes or not prices or len(outcomes) != len(prices):
        return None

    payouts: dict[str, float] = {}
    for outcome, price in zip(outcomes, prices):
        try:
            payouts[str(outcome)] = float(price)
        except (TypeError, ValueError):
            return None

    return {"closed": bool(market["closed"]), "payouts": payouts}


def parse_best_ask(book: dict[str, Any]) -> tuple[float | None, float]:
    asks = book.get("asks")
    if not isinstance(asks, list) or not asks:
        return None, 0.0

    best_price: float | None = None
    best_size = 0.0
    for level in asks:
        if not isinstance(level, dict):
            continue
        try:
            price = float(level["price"])
            size = float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if best_price is None or price < best_price:
            best_price = price
            best_size = size

    if best_price is None:
        return None, 0.0
    return best_price, best_size


async def fetch_active_markets(client: httpx.AsyncClient, settings: Settings) -> list[MarketCandidate]:
    candidates: list[MarketCandidate] = []
    for page in range(MAX_MARKET_PAGES):
        offset = page * MARKETS_PAGE_LIMIT
        response = await client.get(
            f"{settings.gamma_url.rstrip('/')}/markets",
            params={
                "active": "true",
                "closed": "false",
                "limit": MARKETS_PAGE_LIMIT,
                "offset": offset,
            },
        )
        response.raise_for_status()
        markets = response.json()
        if not isinstance(markets, list) or not markets:
            break

        for market in markets:
            if isinstance(market, dict):
                candidates.extend(market_to_candidates(market))

        if len(markets) < MARKETS_PAGE_LIMIT:
            break

    return candidates


async def fetch_best_ask(
    client: httpx.AsyncClient,
    token_id: str,
    settings: Settings | None = None,
    *,
    clob_url: str | None = None,
) -> tuple[float | None, float]:
    base_url = clob_url
    if base_url is None and settings is not None:
        base_url = settings.clob_url
    if base_url is None:
        base_url = Settings().clob_url

    response = await client.get(
        f"{base_url.rstrip('/')}/book",
        params={"token_id": token_id},
    )
    response.raise_for_status()
    book = response.json()
    if not isinstance(book, dict):
        return None, 0.0
    return parse_best_ask(book)


async def fetch_resolution(
    client: httpx.AsyncClient,
    condition_id: str,
    settings: Settings | None = None,
    *,
    market: dict[str, Any] | None = None,
    gamma_url: str | None = None,
) -> dict[str, Any] | None:
    if market is not None:
        resolution = parse_resolution_from_market(market)
        if resolution is not None:
            return resolution

    base_url = gamma_url
    if base_url is None and settings is not None:
        base_url = settings.gamma_url
    if base_url is None:
        base_url = Settings().gamma_url

    response = await client.get(
        f"{base_url.rstrip('/')}/markets",
        params={"condition_ids": condition_id},
    )
    response.raise_for_status()
    markets = response.json()
    if not isinstance(markets, list) or not markets:
        return None

    first = markets[0]
    if not isinstance(first, dict):
        return None
    return parse_resolution_from_market(first)
