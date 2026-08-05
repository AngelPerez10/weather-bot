from __future__ import annotations

import re
from typing import Literal

MarketCategory = Literal["sports", "reject"]

_SPORTS_KEYWORDS = (
    "nba",
    "wnba",
    "nfl",
    "mlb",
    "nhl",
    "soccer",
    "football",
    "futbol",
    "epl",
    "premier league",
    "la liga",
    "liga mx",
    "goal",
    "goals",
    "over 0.5",
    "under 0.5",
    "to score",
    "tennis",
    "ufc",
    "mma",
    "points",
    "spread",
    "o/u",
    "moneyline",
)

# Sports markets are only useful for this strategy when they settle around
# the current game.  League/season futures also contain words such as NBA or
# MLB, but can trap paper capital for months or years.  Keep this gate in the
# semantic classifier so it applies consistently to title, slug and event
# slug, including translated/variant titles.
_LONG_HORIZON_KEYWORDS = (
    "finals",
    "world series",
    "championship",
    "playoffs",
    "playoff",
    "season winner",
    "regular season",
    "division winner",
    "conference winner",
    "cup winner",
    "super bowl",
    "stanley cup",
    "world cup winner",
    "season",
    "futures",
    "future",
    "league winner",
    "win the league",
    "win the title",
    "temporada",
    "campeonato",
    "finales",
    "serie mundial",
    "trade deadline",
    "to be traded",
    "free agency",
    "free agent",
    "draft",
    "mvp",
    "win the award",
)

_REJECT_KEYWORDS = (
    "temperature",
    "temperatura",
)


def classify_market(title: str, slug: str, event_slug: str) -> MarketCategory:
    text = f"{title} {slug} {event_slug}".casefold()

    if any(_contains_keyword(text, keyword) for keyword in _REJECT_KEYWORDS):
        return "reject"

    # Reject long-horizon futures before the broad sports keyword check.
    # Otherwise “NBA Finals 2027” would incorrectly qualify as a late sport.
    if any(_contains_keyword(text, keyword) for keyword in _LONG_HORIZON_KEYWORDS):
        return "reject"

    if any(_contains_keyword(text, keyword) for keyword in _SPORTS_KEYWORDS):
        return "sports"

    # Polymarket soccer events expose several child markets with terse names
    # such as ``Arsenal FC Totals`` or ``1H Totals``.  Those titles do not
    # always contain the word soccer/football, so retain the event only when
    # a football marker (FC/CF or an explicit versus pairing) is present.
    if (
        _contains_keyword(text, "totals")
        or _contains_keyword(text, "total")
        or _contains_keyword(text, "first team to score")
    ) and (
        _contains_keyword(text, "fc")
        or _contains_keyword(text, "cf")
        or re.search(r"(?<![a-z0-9])(?:vs|v)(?![a-z0-9])", text)
    ):
        return "sports"

    return "reject"


def _contains_keyword(text: str, keyword: str) -> bool:
    """Match a market word without treating abbreviations as substrings.

    A plain ``"nfl" in text`` classified unrelated markets such as
    ``inflation`` as sports.  Gamma slugs use hyphens, so an alphanumeric
    boundary is the right compromise: ``nba-lakers`` matches while
    ``influx`` does not.
    """

    pattern = rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])"
    return re.search(pattern, text) is not None
