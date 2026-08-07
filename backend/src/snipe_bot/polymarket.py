from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from snipe_bot.config import Settings
from snipe_bot.universe import MarketCategory, classify_market
from snipe_bot.watchlist import extract_polymarket_slug

logger = logging.getLogger(__name__)

# A bounded concurrent volume scan keeps every cycle well below one second on
# the VPS while still surfacing actionable sports markets first.
MAX_MARKET_PAGES = 8
MARKETS_PAGE_LIMIT = 100
MARKETS_ORDER = "volume24hr"
BOOKS_BATCH_SIZE = 100
SPORTS_MAX_HORIZON = timedelta(hours=48)
# Live soccer markets frequently have only a few hundred dollars of volume,
# so they can sit outside the top volume pages.  A small date-window scan
# keeps those matches visible without walking Gamma's entire catalogue.
SPORTS_EVENT_LOOKBACK = timedelta(hours=6)
SPORTS_EVENT_LOOKAHEAD = timedelta(hours=6)
SPORTS_EVENT_PAGES = 4
MLB_MAIN_EVENT_RE = re.compile(r"^mlb-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}$")
MLB_UNDERROUND_MARKET_TYPES = frozenset(
    {
        "moneyline",
        "spreads",
        "totals",
        "game_team_totals",
        "team_totals",
        "team_totals_home",
        "team_totals_away",
    }
)
MLB_PREVIOUS_DAY_RETENTION = timedelta(hours=12)


@dataclass
class MarketCandidate:
    condition_id: str
    token_id: str
    outcome: str
    title: str
    slug: str
    event_slug: str
    category: MarketCategory
    start_time: datetime | None = None
    end_time: datetime | None = None
    watchlist_ids: tuple[str, ...] = ()
    sports_snapshot: dict[str, Any] | None = None
    fees_enabled: bool = False
    taker_fee_rate: float | None = None


class MarketDiscovery:
    """Serve a cached universe while Gamma refreshes in the background."""

    def __init__(self, refresh_seconds: float = 10.0) -> None:
        self.refresh_seconds = refresh_seconds
        self._candidates: list[MarketCandidate] = []
        self._updated_at = 0.0
        self._refresh_task: asyncio.Task[None] | None = None
        self._watchlist: list[dict[str, Any]] = []
        self._terminal_watch_ids: set[str] = set()
        self._initialized = False

    def set_watchlist(self, items: list[dict[str, Any]]) -> None:
        updated = [dict(item) for item in items]
        if updated == self._watchlist:
            return
        self._watchlist = updated
        active_ids = {str(item.get("id") or "") for item in updated}
        self._terminal_watch_ids.intersection_update(active_ids)
        # Keep candidates belonging to watch items that still exist. Dropping
        # every sports row here made all live cards blink out whenever the
        # operator added/removed one match or Gamma briefly returned a 429.
        self._candidates = [
            candidate
            for candidate in self._candidates
            if candidate.category != "sports"
            or bool(active_ids.intersection(candidate.watchlist_ids))
        ]
        # Force a refresh, but never re-enter the blocking first-fetch path.
        # Resetting ``_initialized`` made every "Vigilar" click stall the worker
        # on a full Gamma crawl (one event + more-markets each), which froze the
        # dashboard while several fixtures were added in a row.
        self._updated_at = float("-inf")
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            self._refresh_task = None

    def _merge_with_cached_watchlist(
        self,
        candidates: list[MarketCandidate],
    ) -> list[MarketCandidate]:
        """Retain a watched event when an exact Gamma refresh is incomplete."""
        active_ids = {str(item.get("id") or "") for item in self._watchlist}
        fresh_watch_ids = {
            item_id
            for candidate in candidates
            if candidate.category == "sports"
            for item_id in candidate.watchlist_ids
        }
        existing_keys = {
            (candidate.condition_id, candidate.token_id, candidate.outcome)
            for candidate in candidates
        }
        retained = [
            candidate
            for candidate in self._candidates
            if candidate.category == "sports"
            and bool(active_ids.intersection(candidate.watchlist_ids))
            and not bool(fresh_watch_ids.intersection(candidate.watchlist_ids))
            and (candidate.condition_id, candidate.token_id, candidate.outcome) not in existing_keys
        ]
        return [*candidates, *retained]

    async def fetch(self, client: httpx.AsyncClient, settings: Settings) -> list[MarketCandidate]:
        now = asyncio.get_running_loop().time()
        if not self._initialized:
            if now < self._updated_at + self.refresh_seconds:
                return self._candidates
            terminal_watch_ids: set[str] = set()
            try:
                candidates = await fetch_active_markets(
                    client,
                    settings,
                    self._watchlist,
                    terminal_watch_ids=terminal_watch_ids,
                )
            except Exception:
                # A Gamma/CLOB outage must not turn the 50ms entry loop into
                # a tight retry storm or starve the local API. Keep the last
                # good cache (if any) and retry on the normal refresh cadence.
                self._initialized = True
                self._updated_at = now
                return self._candidates
            self._candidates = self._merge_with_cached_watchlist(candidates)
            self._terminal_watch_ids.update(terminal_watch_ids)
            self._updated_at = asyncio.get_running_loop().time()
            self._initialized = True
            return self._candidates

        if (
            (now - self._updated_at >= self.refresh_seconds or self._updated_at < 0)
            and self._watch_refresh_due()
            and (self._refresh_task is None or self._refresh_task.done())
        ):
            self._refresh_task = asyncio.create_task(self._refresh(client, settings))
        return self._candidates

    def _watch_refresh_due(self) -> bool:
        """Avoid polling future fixtures until their Polymarket start time.

        The first exact Gamma lookup is still required to learn the kickoff
        timestamp. Once it is cached, scheduled fixtures are served locally
        until the countdown reaches zero; the next normal refresh then picks
        up live/closed state and its child books.
        """

        active_ids = {str(item.get("id") or "") for item in self._watchlist if item.get("id")}
        covered_ids = {
            item_id
            for candidate in self._candidates
            if candidate.category == "sports"
            for item_id in candidate.watchlist_ids
        }
        # Newly added watches must refresh immediately even when every cached
        # fixture is still scheduled for later.
        if active_ids - covered_ids:
            return True
        watched = [
            candidate
            for candidate in self._candidates
            if candidate.category == "sports" and candidate.watchlist_ids
        ]
        if not watched:
            return True
        now = datetime.now(UTC)
        for candidate in watched:
            if candidate.start_time is None or candidate.start_time <= now:
                return True
        return False

    async def _refresh(self, client: httpx.AsyncClient, settings: Settings) -> None:
        terminal_watch_ids: set[str] = set()
        try:
            candidates = await fetch_active_markets(
                client,
                settings,
                self._watchlist,
                terminal_watch_ids=terminal_watch_ids,
            )
        except Exception:
            # Back off failed background refreshes instead of scheduling a new
            # network task on every fast-lane cycle.
            self._updated_at = asyncio.get_running_loop().time()
            return
        self._candidates = self._merge_with_cached_watchlist(candidates)
        self._terminal_watch_ids.update(terminal_watch_ids)
        self._updated_at = asyncio.get_running_loop().time()

    def consume_terminal_watch_ids(self) -> set[str]:
        terminal = set(self._terminal_watch_ids)
        self._terminal_watch_ids.clear()
        return terminal

    async def stop(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass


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


def compose_event_market_title(event_title: str, question: str) -> str:
    """Prefix a child market with its event without repeating the matchup."""

    event = " ".join(event_title.split())
    market_question = " ".join(question.split())
    if not event:
        return market_question
    if not market_question:
        return event
    event_key = event.casefold()
    question_key = market_question.casefold()
    if question_key == event_key or question_key.startswith(f"{event_key}:") or question_key.startswith(
        f"{event_key} —"
    ) or question_key.startswith(f"{event_key} -"):
        return market_question
    if question_key.startswith(event_key):
        return market_question
    return f"{event} — {market_question}"


def _market_end_date(market: dict[str, Any]) -> datetime | None:
    value = market.get("endDate") or market.get("end_date")
    if not value:
        events = market.get("events")
        if isinstance(events, list) and events and isinstance(events[0], dict):
            value = events[0].get("endDate") or events[0].get("end_date")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _market_start_date(market: dict[str, Any]) -> datetime | None:
    value = market.get("startTime") or market.get("start_time")
    if not value:
        events = market.get("events")
        if isinstance(events, list) and events and isinstance(events[0], dict):
            value = events[0].get("startTime") or events[0].get("startDate")
    if not value:
        value = market.get("startDate") or market.get("start_date")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _sports_is_near_term(market: dict[str, Any]) -> bool:
    """Keep game/near-term sports and reject tournament/season futures."""

    end_date = _market_end_date(market)
    if end_date is None:
        # Some older Gamma records omit dates; semantic keyword filters still
        # reject the known futures, while preserving ordinary game markets.
        return True
    return end_date <= datetime.now(UTC) + SPORTS_MAX_HORIZON


def market_to_candidates(
    market: dict[str, Any],
    *,
    force_sports: bool = False,
) -> list[MarketCandidate]:
    title = _market_title(market)
    slug = str(market.get("slug") or "")
    event_slug = _event_slug(market)
    category = "sports" if force_sports else classify_market(title, slug, event_slug)
    if category == "reject":
        return []
    if category == "sports" and not _sports_is_near_term(market):
        return []

    condition_id = str(market.get("conditionId") or market.get("condition_id") or "")
    if not condition_id:
        return []

    candidates: list[MarketCandidate] = []
    start_time = _market_start_date(market)
    end_time = _market_end_date(market)
    sports_snapshot: dict[str, Any] | None = None
    fee_schedule = market.get("feeSchedule")
    try:
        taker_fee_rate = (
            float(fee_schedule.get("rate"))
            if isinstance(fee_schedule, dict) and fee_schedule.get("rate") is not None
            else None
        )
    except (TypeError, ValueError):
        taker_fee_rate = None
    events = market.get("events")
    event = events[0] if isinstance(events, list) and events and isinstance(events[0], dict) else None
    if category == "sports" and event is not None:
        teams = [team for team in (event.get("teams") or []) if isinstance(team, dict)]
        home = next((team for team in teams if team.get("ordering") == "home"), None)
        away = next((team for team in teams if team.get("ordering") == "away"), None)
        sport = event.get("sport")
        league = sport.get("sport") if isinstance(sport, dict) else sport
        sports_snapshot = {
            "league": str(league or "soccer"),
            "home_team": str(home.get("name")) if home and home.get("name") else None,
            "away_team": str(away.get("name")) if away and away.get("name") else None,
            "home_logo": str(home.get("logo")) if home and home.get("logo") else None,
            "away_logo": str(away.get("logo")) if away and away.get("logo") else None,
            "status": str(
                event.get("gameStatus")
                or ("live" if event.get("live") and not event.get("ended") else event.get("period"))
                or ""
            ),
            "live": bool(event.get("live")),
            "ended": bool(event.get("ended")),
            "score": str(event.get("score")) if event.get("score") is not None else None,
            "period": str(event.get("period")) if event.get("period") is not None else None,
            "elapsed": str(event.get("elapsed")) if event.get("elapsed") is not None else None,
        }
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
                start_time=start_time,
                end_time=end_time,
                sports_snapshot=sports_snapshot,
                fees_enabled=bool(market.get("feesEnabled") or market.get("fees_enabled")),
                taker_fee_rate=taker_fee_rate,
            )
        )
    return candidates


def _watch_compact(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]", "", folded)


def _watchlist_ids_for_candidate(
    candidate: MarketCandidate,
    watchlist: list[dict[str, Any]],
) -> tuple[str, ...]:
    haystack = _watch_compact(f"{candidate.title} {candidate.slug} {candidate.event_slug}")
    ids: list[str] = []
    for item in watchlist:
        item_id = str(item.get("id") or "")
        query = str(item.get("query") or "")
        slug = str(item.get("slug") or extract_polymarket_slug(query) or "")
        if not item_id:
            continue
        if slug and slug.casefold() == candidate.event_slug.casefold():
            ids.append(item_id)
            continue
        tokens = [
            _watch_compact(token)
            for token in re.split(r"[^a-zA-Z0-9]+", query)
            if len(token) >= 3 and token.casefold() not in {"the", "and", "vs", "fc"}
        ]
        if tokens and all(token in haystack for token in tokens):
            ids.append(item_id)
    return tuple(dict.fromkeys(ids))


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


def parse_resolution_from_clob_market(market: dict[str, Any]) -> dict[str, Any] | None:
    """Parse the CLOB market shape used after Gamma retires sports props."""
    if "closed" not in market:
        return None

    tokens = market.get("tokens")
    if not isinstance(tokens, list) or not tokens:
        return None

    payouts: dict[str, float] = {}
    for token in tokens:
        if not isinstance(token, dict) or token.get("outcome") is None:
            return None
        try:
            payouts[str(token["outcome"])] = float(token["price"])
        except (KeyError, TypeError, ValueError):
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


async def fetch_mlb_daily_markets(
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> list[MarketCandidate]:
    """Return binary underround legs for the current MLB slate.

    MLB is intentionally discovered outside the operator's soccer watchlist.
    The exact Gamma series and canonical game slug prevent season futures,
    First-5 derivative events and other baseball leagues from leaking into
    the executable paper universe.
    """

    if not settings.arb_mlb_daily_enabled:
        return []

    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    local_day = current.astimezone(ZoneInfo(settings.arb_mlb_timezone)).date()
    requested_days = (local_day, local_day - timedelta(days=1))

    async def fetch_day(day: object) -> list[dict[str, Any]]:
        response = await client.get(
            f"{settings.gamma_url.rstrip('/')}/events/keyset",
            params={
                "series_id": settings.arb_mlb_series_id,
                "active": "true",
                "closed": "false",
                "event_date": str(day),
                "limit": 100,
            },
        )
        response.raise_for_status()
        payload = response.json()
        events = payload.get("events") if isinstance(payload, dict) else payload
        return [event for event in events or [] if isinstance(event, dict)]

    pages = await asyncio.gather(
        *(fetch_day(day) for day in requested_days),
        return_exceptions=True,
    )
    good_pages = [page for page in pages if isinstance(page, list)]
    if not good_pages:
        failure = next((page for page in pages if isinstance(page, BaseException)), None)
        if failure is not None:
            raise failure
        return []

    candidates: list[MarketCandidate] = []
    for events in good_pages:
        for event in events:
            slug = str(event.get("slug") or "").casefold()
            if not MLB_MAIN_EVENT_RE.fullmatch(slug):
                continue
            if event.get("closed") is True or event.get("ended") is True:
                continue

            event_day = str(event.get("eventDate") or "")
            if event_day not in {str(day) for day in requested_days}:
                continue
            if event_day != str(local_day):
                start_time = _market_start_date(event)
                if (
                    start_time is None
                    or start_time > current
                    or current - start_time > MLB_PREVIOUS_DAY_RETENTION
                ):
                    continue

            event_info = {
                key: event.get(key)
                for key in (
                    "slug",
                    "title",
                    "startTime",
                    "startDate",
                    "endDate",
                    "live",
                    "ended",
                    "gameStatus",
                    "score",
                    "period",
                    "elapsed",
                    "sport",
                    "teams",
                )
                if event.get(key) is not None
            }
            event_info["slug"] = slug
            event_info.setdefault("sport", {"sport": "mlb"})
            event_title = str(event.get("title") or "")

            for raw_market in event.get("markets") or []:
                if not isinstance(raw_market, dict):
                    continue
                market_type = str(raw_market.get("sportsMarketType") or "").casefold()
                if market_type not in MLB_UNDERROUND_MARKET_TYPES:
                    continue
                if (
                    raw_market.get("closed") is True
                    or raw_market.get("active") is False
                    or raw_market.get("acceptingOrders") is False
                ):
                    continue
                market = dict(raw_market)
                market["events"] = [event_info]
                market["question"] = compose_event_market_title(
                    event_title,
                    str(market.get("question") or market.get("title") or ""),
                )
                candidates.extend(market_to_candidates(market, force_sports=True))

    unique: dict[tuple[str, str], MarketCandidate] = {}
    for candidate in candidates:
        unique.setdefault((candidate.condition_id, candidate.token_id), candidate)
    return list(unique.values())


async def fetch_active_markets(
    client: httpx.AsyncClient,
    settings: Settings,
    watchlist: list[dict[str, Any]] | None = None,
    *,
    terminal_watch_ids: set[str] | None = None,
) -> list[MarketCandidate]:
    candidates: list[MarketCandidate] = []

    def add_automatic_market(market: dict[str, Any]) -> None:
        parsed = market_to_candidates(market)
        if settings.sports_manual_only:
            parsed = [candidate for candidate in parsed if candidate.category != "sports"]
        candidates.extend(parsed)

    async def fetch_page(page: int) -> list[dict[str, Any]]:
        offset = page * MARKETS_PAGE_LIMIT
        try:
            response = await client.get(
                f"{settings.gamma_url.rstrip('/')}/markets",
                params={
                    "active": "true",
                    "closed": "false",
                    "limit": MARKETS_PAGE_LIMIT,
                    "offset": offset,
                    # Gamma's default ordering can put stale long-dated markets
                    # ahead of the live sports tape.  Order by current volume so
                    # the bounded scan sees actionable markets first.
                    "order": MARKETS_ORDER,
                    "ascending": "false",
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Gamma returns 422 instead of an empty page once offset reaches
            # the current pagination boundary.  Treat that as end-of-data;
            # other statuses still surface as real cycle failures.
            if exc.response.status_code == 422:
                return []
            raise
        markets = response.json()
        if not isinstance(markets, list) or not markets:
            return []
        return [market for market in markets if isinstance(market, dict)]

    # These pages are independent. Concurrent requests remove the old
    # sequential 30-page bottleneck while still respecting Gamma's bounded
    # scan and leaving the targeted event query below for low-volume windows.
    # Manual-only sports mode skips the broad catalogue scan entirely.
    page_results = (
        []
        if settings.sports_manual_only
        else await asyncio.gather(*(fetch_page(page) for page in range(MAX_MARKET_PAGES)))
    )
    for markets in page_results:
        for market in markets:
            add_automatic_market(market)

    # Low-volume live sports markets are often absent from the bounded /markets
    # volume pages.  Gamma supports end-date filters on /events; query a nearby
    # window so in-play football Totals/1H/2H child markets stay visible.
    now = datetime.now(UTC)
    async def fetch_event_page(
        *,
        offset: int,
        lookback: timedelta,
        lookahead: timedelta,
    ) -> list[dict[str, Any]]:
        try:
            response = await client.get(
                f"{settings.gamma_url.rstrip('/')}/events",
                params={
                    "active": "true",
                    "closed": "false",
                    "limit": MARKETS_PAGE_LIMIT,
                    "offset": offset,
                    "end_date_min": (now - lookback).isoformat().replace("+00:00", "Z"),
                    "end_date_max": (now + lookahead).isoformat().replace("+00:00", "Z"),
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 422:
                return []
            raise
        payload = response.json()
        return [event for event in payload if isinstance(event, dict)] if isinstance(payload, list) else []

    event_queries = []
    if not settings.sports_manual_only:
        event_queries.extend(
            fetch_event_page(
                offset=page * MARKETS_PAGE_LIMIT,
                lookback=SPORTS_EVENT_LOOKBACK,
                lookahead=SPORTS_EVENT_LOOKAHEAD,
            )
            for page in range(SPORTS_EVENT_PAGES)
        )
    event_pages = await asyncio.gather(*event_queries) if event_queries else []
    for events in event_pages:
        for event in events:
            event_info = {
                key: event.get(key)
                for key in ("slug", "startTime", "startDate", "endDate", "live", "ended", "gameStatus")
                if event.get(key) is not None
            }
            for raw_market in event.get("markets") or []:
                if not isinstance(raw_market, dict):
                    continue
                market = dict(raw_market)
                existing_events = market.get("events")
                if not isinstance(existing_events, list) or not existing_events:
                    market["events"] = [event_info]
                add_automatic_market(market)

    # A manually supplied Polymarket event URL/slug gets an exact Gamma lookup
    # even when the event has little volume and falls outside the bounded
    # catalogue pages. In manual-only mode an exact URL/slug is required;
    # there is deliberately no automatic football catalogue scan.
    watch_slug_ids: dict[str, set[str]] = {}
    for item in watchlist or []:
        slug = str(item.get("slug") or extract_polymarket_slug(str(item.get("query") or "")) or "")
        item_id = str(item.get("id") or "")
        if slug:
            watch_slug_ids.setdefault(slug, set())
            if item_id:
                watch_slug_ids[slug].add(item_id)

    async def fetch_watched_event(slug: str) -> tuple[list[MarketCandidate], bool]:
        """Load the main game and its grouped sports child markets.

        Polymarket's sports UI stores moneyline under the watched slug and
        Totals/Team Totals/BTTS under a sibling event named
        ``<slug>-more-markets``.  Gamma's main event response therefore looks
        complete while exposing only three markets unless that sibling is
        queried explicitly.
        """
        try:
            response = await client.get(f"{settings.gamma_url.rstrip('/')}/events/slug/{slug}")
            response.raise_for_status()
            event = response.json()
        except (httpx.HTTPError, ValueError):
            return [], False
        if not isinstance(event, dict):
            return [], False
        if event.get("closed") is True or event.get("ended") is True:
            return [], True

        root_slug = str(event.get("slug") or slug)
        event_info = {
            key: event.get(key)
            for key in (
                "slug",
                "title",
                "startTime",
                "startDate",
                "endDate",
                "live",
                "ended",
                "gameStatus",
                "score",
                "period",
                "elapsed",
                "sport",
                "teams",
            )
            if event.get(key) is not None
        }
        # SportsFeed accepts the root slug and aliases its -more-markets form.
        event_info["slug"] = root_slug.removesuffix("-more-markets")
        event_title = str(event.get("title") or event.get("question") or "")
        events_to_parse: list[dict[str, Any]] = [event]

        sports_event = bool(
            event.get("gameId")
            or event.get("sport")
            or event.get("teams")
            or any(
                isinstance(market, dict) and market.get("sportsMarketType")
                for market in (event.get("markets") or [])
            )
        )
        if sports_event and not root_slug.endswith("-more-markets"):
            try:
                sibling_response = await client.get(
                    f"{settings.gamma_url.rstrip('/')}/events/slug/{root_slug}-more-markets"
                )
                if sibling_response.status_code < 400:
                    sibling = sibling_response.json()
                    if isinstance(sibling, dict):
                        events_to_parse.append(sibling)
            except (httpx.HTTPError, ValueError):
                # Keep the main event usable; retry the sibling next cycle.
                logger.debug("sports sibling market lookup failed", exc_info=True)

        watched_candidates: list[MarketCandidate] = []
        for source_event in events_to_parse:
            source_info = dict(event_info)
            source_info.update(
                {
                    key: source_event.get(key)
                    for key in (
                        "title",
                        "startTime",
                        "startDate",
                        "endDate",
                        "live",
                        "ended",
                        "gameStatus",
                        "score",
                        "period",
                        "elapsed",
                        "sport",
                        "teams",
                    )
                    if source_event.get(key) is not None
                }
            )
            source_info["slug"] = root_slug.removesuffix("-more-markets")
            for raw_market in source_event.get("markets") or []:
                if not isinstance(raw_market, dict):
                    continue
                market = dict(raw_market)
                if not isinstance(market.get("events"), list) or not market.get("events"):
                    market["events"] = [source_info]
                # Keep both team names in child questions for Sportradar
                # matching (e.g. a Team Totals market names only one side).
                if event_title:
                    question = str(market.get("question") or market.get("title") or "")
                    market["question"] = compose_event_market_title(event_title, question)
                watched_candidates.extend(market_to_candidates(market, force_sports=True))
        return watched_candidates, False

    if watch_slug_ids:
        watched_pages = await asyncio.gather(*(fetch_watched_event(slug) for slug in watch_slug_ids))
        for slug, (watched, terminal) in zip(watch_slug_ids, watched_pages):
            candidates.extend(watched)
            if terminal and terminal_watch_ids is not None:
                terminal_watch_ids.update(watch_slug_ids[slug])

    # Mark both exact URL matches and free-text matches for the watch panel.
    for candidate in candidates:
        candidate.watchlist_ids = _watchlist_ids_for_candidate(candidate, watchlist or [])

    # Gamma can surface the same condition on adjacent pages while its
    # volume ordering changes.  Never query or consider an outcome twice in
    # one cycle; duplicate entries otherwise consume an extra CLOB request
    # and only end up as duplicate_position skips.
    unique: dict[tuple[str, str], MarketCandidate] = {}
    for candidate in candidates:
        unique.setdefault((candidate.condition_id, candidate.token_id), candidate)
    return list(unique.values())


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

    try:
        response = await client.get(
            f"{base_url.rstrip('/')}/book",
            params={"token_id": token_id},
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        # Gamma can briefly retain an active market after its CLOB token has
        # been retired.  A missing book is a normal skip, not a cycle-wide
        # failure that should prevent other candidates from being evaluated.
        if exc.response.status_code == 404:
            return None, 0.0
        raise
    book = response.json()
    if not isinstance(book, dict):
        return None, 0.0
    return parse_best_ask(book)


async def fetch_best_asks(
    client: httpx.AsyncClient,
    token_ids: list[str],
    settings: Settings | None = None,
    *,
    clob_url: str | None = None,
) -> dict[str, tuple[float | None, float]]:
    """Fetch best asks for many tokens using the public CLOB batch endpoint.

    Gamma can expose hundreds of active sports outcomes.  Calling
    ``GET /book`` once per token made the scanner too slow and left it looking
    at only the first few high-volume markets.  ``POST /books`` keeps the
    request count low while preserving the same best-ask/depth calculation.
    Missing or retired tokens are simply absent from the response and are
    treated as normal skips.
    """

    if not token_ids:
        return {}

    base_url = clob_url
    if base_url is None and settings is not None:
        base_url = settings.clob_url
    if base_url is None:
        base_url = Settings().clob_url

    unique_token_ids = list(dict.fromkeys(str(token_id) for token_id in token_ids))
    batches = [
        unique_token_ids[offset : offset + BOOKS_BATCH_SIZE]
        for offset in range(0, len(unique_token_ids), BOOKS_BATCH_SIZE)
    ]

    async def fetch_batch(batch: list[str]) -> list[dict[str, Any]]:
        try:
            response = await client.post(
                f"{base_url.rstrip('/')}/books",
                json=[{"token_id": token_id} for token_id in batch],
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            logger.debug("CLOB books batch failed (%d tokens)", len(batch))
            return []
        return [book for book in payload if isinstance(book, dict)] if isinstance(payload, list) else []

    books_by_token: dict[str, tuple[float | None, float]] = {}
    for payload in await asyncio.gather(*(fetch_batch(batch) for batch in batches)):
        for book in payload:
            if not isinstance(book, dict):
                continue
            token_id = book.get("asset_id") or book.get("token_id")
            if not token_id:
                continue
            books_by_token[str(token_id)] = parse_best_ask(book)

    return books_by_token


async def fetch_resolution(
    client: httpx.AsyncClient,
    condition_id: str,
    settings: Settings | None = None,
    *,
    market: dict[str, Any] | None = None,
    gamma_url: str | None = None,
    clob_url: str | None = None,
    event_slug: str | None = None,
    title: str | None = None,
    opened_ts: int | None = None,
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

    normalized_condition = condition_id.casefold()

    def matching_resolution(markets: Any) -> dict[str, Any] | None:
        if not isinstance(markets, list):
            return None
        for raw_market in markets:
            if not isinstance(raw_market, dict):
                continue
            market_condition = str(raw_market.get("conditionId") or raw_market.get("condition_id") or "").casefold()
            if market_condition != normalized_condition:
                continue
            resolution = parse_resolution_from_market(raw_market)
            if resolution is not None:
                return resolution
        return None

    # The direct condition-id filter is fastest, but Gamma may briefly return
    # an empty list for a just-closed 5m market.  Never accept the first
    # unrelated market from that endpoint.
    response = await client.get(
        f"{base_url.rstrip('/')}/markets",
        params={"condition_ids": condition_id},
    )
    response.raise_for_status()
    direct_resolution = matching_resolution(response.json())
    # A just-closed market can be returned by `/markets` with stale
    # `closed=false`/prices.  Keep that as a fallback, but continue to the
    # event endpoint so an authoritative closed settlement can supersede it.
    if direct_resolution is not None and direct_resolution.get("closed"):
        return direct_resolution

    async def resolution_from_event(slug: str) -> dict[str, Any] | None:
        if not slug:
            return None
        event_response = await client.get(f"{base_url.rstrip('/')}/events/slug/{slug}")
        if event_response.status_code == 404:
            return None
        event_response.raise_for_status()
        event = event_response.json()
        if not isinstance(event, dict):
            return None
        return matching_resolution(event.get("markets"))

    # New positions carry the exact event slug.  Resolve from the event's
    # nested markets, which reliably includes outcomePrices and closed.
    if event_slug:
        resolution = await resolution_from_event(event_slug)
        if resolution is not None and resolution.get("closed"):
            return resolution
        if resolution is not None:
            direct_resolution = resolution

    # Gamma removes some settled sports props (totals, BTTS, team totals)
    # from both its condition-id lookup and the parent event. The official
    # CLOB condition endpoint keeps those markets and their winning token,
    # so use it only when Gamma could not find the condition at all.
    if direct_resolution is None:
        clob_base_url = clob_url
        if clob_base_url is None and settings is not None:
            clob_base_url = settings.clob_url
        if clob_base_url is None:
            clob_base_url = Settings().clob_url
        clob_response = await client.get(
            f"{clob_base_url.rstrip('/')}/markets/{condition_id}"
        )
        if clob_response.status_code != 404:
            clob_response.raise_for_status()
            clob_payload = clob_response.json()
            if isinstance(clob_payload, dict):
                clob_resolution = parse_resolution_from_clob_market(clob_payload)
                if clob_resolution is not None:
                    return clob_resolution

    # Legacy positions may not carry an event slug. If the exact condition-id
    # endpoint already found the market, trust that open result for this poll.
    # The old path additionally decoded up to 100 nearby events every second
    # for every open position, consuming the VPS core needed by goal handling.
    if not event_slug and direct_resolution is not None:
        return direct_resolution

    # Backward-compatible fallback for positions opened before event_slug was
    # persisted: search closed events whose end date is near the buy time.
    # This is bounded to a small window so it remains cheap every 3 seconds.
    if opened_ts:
        event_time = datetime.fromtimestamp(opened_ts, tz=UTC)
        params = {
            "closed": "true",
            "limit": 100,
            "end_date_min": (event_time - timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
            "end_date_max": (event_time + timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
        }
        event_response = await client.get(f"{base_url.rstrip('/')}/events", params=params)
        if event_response.status_code == 422:
            # Some Gamma deployments reject closed/date combinations.  Retry
            # the same bounded date query without the optional closed filter.
            params.pop("closed", None)
            event_response = await client.get(f"{base_url.rstrip('/')}/events", params=params)
        event_response.raise_for_status()
        events = event_response.json()
        if isinstance(events, list):
            for event in events:
                if not isinstance(event, dict):
                    continue
                resolution = matching_resolution(event.get("markets"))
                if resolution is not None:
                    # Keep the slug in the response so the caller can cache
                    # it on legacy positions and avoid repeating the date
                    # search on every three-second cycle.
                    resolution["event_slug"] = event.get("slug")
                    return resolution

    return direct_resolution
