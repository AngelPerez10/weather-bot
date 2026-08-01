from __future__ import annotations

from typing import Literal

MarketCategory = Literal["crypto_updown", "sports", "reject"]

_SPORTS_KEYWORDS = (
    "nba",
    "nfl",
    "mlb",
    "nhl",
    "soccer",
    "points",
    "spread",
    "o/u",
    "moneyline",
)

_REJECT_KEYWORDS = (
    "temperature",
    "temperatura",
)


def classify_market(title: str, slug: str, event_slug: str) -> MarketCategory:
    text = f"{title} {slug} {event_slug}".casefold()

    if "up or down" in text:
        return "crypto_updown"

    if any(keyword in text for keyword in _SPORTS_KEYWORDS):
        return "sports"

    if any(keyword in text for keyword in _REJECT_KEYWORDS):
        return "reject"

    return "reject"
