import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from snipe_bot.config import Settings
from snipe_bot.polymarket import (
    MarketCandidate,
    compose_event_market_title,
    market_to_candidates,
    parse_best_ask,
    parse_outcome_tokens,
    parse_resolution_from_market,
    fetch_best_asks,
    fetch_mlb_daily_markets,
    fetch_resolution,
    fetch_active_markets,
)


def test_compose_event_market_title_avoids_duplicate_matchup():
    event = "Inter Miami CF vs. Columbus Crew"
    already = "Inter Miami CF vs. Columbus Crew: Both Teams to Score in Second Half"
    assert compose_event_market_title(event, already) == already
    assert (
        compose_event_market_title(event, "O/U 3.5")
        == "Inter Miami CF vs. Columbus Crew — O/U 3.5"
    )
    assert compose_event_market_title(event, event) == event

YES_NO_MARKET = {
    "conditionId": "0xabc123",
    "question": "Will BTC hit 100k?",
    "slug": "btc-100k-yes-no",
    "outcomes": '["Yes", "No"]',
    "clobTokenIds": '["111", "222"]',
    "events": [{"slug": "btc-100k-event"}],
}

UP_DOWN_MARKET = {
    "conditionId": "0xdef456",
    "question": "Bitcoin Up or Down - March 23, 9:20PM-9:25PM ET",
    "slug": "btc-updown-march-23",
    "outcomes": ["Up", "Down"],
    "clobTokenIds": ["333", "444"],
    "events": [{"slug": "btc-updown-march-23"}],
}

SPORTS_MARKET = {
    "conditionId": "0xsports1",
    "question": "Ace Bailey: Points O/U 16.5",
    "slug": "nba-ace-bailey-points",
    "outcomes": ["Over", "Under"],
    "clobTokenIds": ["555", "666"],
    "events": [{"slug": "nba-tor-uta-2026-03-23"}],
}

TOKENS_ARRAY_MARKET = {
    "conditionId": "0xtokens1",
    "question": "Lakers vs Celtics",
    "slug": "nba-lakers-celtics",
    "tokens": [
        {"token_id": "777", "outcome": "Lakers"},
        {"token_id": "888", "outcome": "Celtics"},
    ],
    "events": [{"slug": "nba-lakers-celtics-2026-03-23"}],
}

REJECT_MARKET = {
    "conditionId": "0xweather1",
    "question": "Highest temperature in NYC on July 31",
    "slug": "highest-temperature-in-nyc",
    "outcomes": ["Yes", "No"],
    "clobTokenIds": ["999", "1000"],
    "events": [{"slug": "highest-temperature-in-nyc"}],
}

RESOLVED_MARKET = {
    "conditionId": "0xresolved1",
    "closed": True,
    "outcomes": '["Yes", "No"]',
    "outcomePrices": '["1", "0"]',
}

OPEN_MARKET = {
    "conditionId": "0xopen1",
    "closed": False,
    "outcomes": ["Yes", "No"],
    "outcomePrices": ["0.98", "0.02"],
}


def test_parse_outcome_tokens_yes_no_json_strings():
    pairs = parse_outcome_tokens(YES_NO_MARKET)
    assert pairs == [("Yes", "111"), ("No", "222")]


def test_parse_outcome_tokens_up_down_arrays():
    pairs = parse_outcome_tokens(UP_DOWN_MARKET)
    assert pairs == [("Up", "333"), ("Down", "444")]


def test_parse_outcome_tokens_from_tokens_array():
    pairs = parse_outcome_tokens(TOKENS_ARRAY_MARKET)
    assert pairs == [("Lakers", "777"), ("Celtics", "888")]


def test_parse_outcome_tokens_empty_when_missing():
    assert parse_outcome_tokens({"conditionId": "0xempty"}) == []


def test_market_to_candidates_crypto_updown():
    assert market_to_candidates(UP_DOWN_MARKET) == []


def test_market_to_candidates_sports():
    candidates = market_to_candidates(SPORTS_MARKET)
    assert len(candidates) == 2
    assert all(c.category == "sports" for c in candidates)


def test_market_to_candidates_preserves_dynamic_fee_flag():
    candidates = market_to_candidates(
        {**SPORTS_MARKET, "feesEnabled": True, "feeSchedule": {"rate": 0.05}}
    )

    assert candidates
    assert all(candidate.fees_enabled for candidate in candidates)
    assert all(candidate.taker_fee_rate == 0.05 for candidate in candidates)
    assert candidates[0].outcome == "Over"
    assert candidates[0].event_slug == "nba-tor-uta-2026-03-23"


def test_market_to_candidates_keeps_gamma_live_score_for_dashboard_fallback():
    market = {
        **SPORTS_MARKET,
        "events": [
            {
                "slug": "mls-lag-dal-2026-08-01",
                "live": True,
                "ended": False,
                "score": "0-0",
                "period": "HT",
                "elapsed": "",
                "sport": {"sport": "mls"},
                "teams": [
                    {"name": "Los Angeles Galaxy", "ordering": "home", "logo": "home.png"},
                    {"name": "FC Dallas", "ordering": "away", "logo": "away.png"},
                ],
            }
        ],
    }

    candidate = market_to_candidates(market, force_sports=True)[0]

    assert candidate.sports_snapshot == {
        "league": "mls",
        "home_team": "Los Angeles Galaxy",
        "away_team": "FC Dallas",
        "home_logo": "home.png",
        "away_logo": "away.png",
        "status": "live",
        "live": True,
        "ended": False,
        "score": "0-0",
        "period": "HT",
        "elapsed": "",
    }


def test_market_to_candidates_rejects_weather():
    assert market_to_candidates(REJECT_MARKET) == []


def test_market_to_candidates_rejects_dated_sports_futures():
    future_sports = {
        **SPORTS_MARKET,
        "endDate": "2099-09-13T00:00:00Z",
    }
    assert market_to_candidates(future_sports) == []


def test_parse_resolution_closed_market():
    resolution = parse_resolution_from_market(RESOLVED_MARKET)
    assert resolution == {"closed": True, "payouts": {"Yes": 1.0, "No": 0.0}}


def test_parse_resolution_open_market():
    resolution = parse_resolution_from_market(OPEN_MARKET)
    assert resolution == {"closed": False, "payouts": {"Yes": 0.98, "No": 0.02}}


def test_parse_resolution_unknown_when_missing_data():
    assert parse_resolution_from_market({"conditionId": "0xunknown"}) is None


def test_parse_best_ask_picks_lowest_price():
    book = {
        "asks": [
            {"price": "0.99", "size": "10"},
            {"price": "0.98", "size": "25"},
            {"price": "0.51", "size": "100"},
        ]
    }
    assert parse_best_ask(book) == (0.51, 100.0)


def test_parse_best_ask_empty_book():
    assert parse_best_ask({"asks": []}) == (None, 0.0)
    assert parse_best_ask({}) == (None, 0.0)


@pytest.mark.asyncio
async def test_fetch_best_asks_uses_asset_id_and_skips_missing_books():
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return [
                {
                    "asset_id": "tok-1",
                    "asks": [{"price": "0.99", "size": "12"}],
                }
            ]

    client = AsyncMock()
    client.post = AsyncMock(return_value=Response())

    books = await fetch_best_asks(client, ["tok-1", "retired"], clob_url="https://clob.test")

    assert books == {"tok-1": (0.99, 12.0)}
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_mlb_daily_markets_keeps_main_same_day_binary_lines_only():
    def market(condition_id: str, market_type: str, *, active: bool = True) -> dict:
        return {
            "conditionId": condition_id,
            "question": f"Market {condition_id}",
            "slug": f"market-{condition_id}",
            "sportsMarketType": market_type,
            "outcomes": ["Yes", "No"],
            "clobTokenIds": [f"{condition_id}-yes", f"{condition_id}-no"],
            "active": active,
            "closed": False,
            "acceptingOrders": True,
            "endDate": "2026-08-06T08:00:00Z",
        }

    current_event = {
        "slug": "mlb-tor-hou-2026-08-05",
        "title": "Toronto Blue Jays vs. Houston Astros",
        "eventDate": "2026-08-05",
        "startTime": "2026-08-05T22:40:00Z",
        "active": True,
        "closed": False,
        "markets": [
            market("moneyline", "moneyline"),
            market("spread", "spreads"),
            market("total", "totals"),
            market("team-total", "game_team_totals"),
            market("nrfi", "nrfi"),
            market("first-five", "baseball_team_first_five_total"),
            market("inactive", "totals", active=False),
        ],
    }
    derived_event = {
        **current_event,
        "slug": "mlb-tor-hou-2026-08-05-first-five-winner",
        "markets": [market("derived", "moneyline")],
    }
    previous_live_event = {
        **current_event,
        "slug": "mlb-lad-chc-2026-08-04",
        "title": "Los Angeles Dodgers vs. Chicago Cubs",
        "eventDate": "2026-08-04",
        "startTime": "2026-08-05T12:00:00Z",
        "markets": [market("previous-total", "totals")],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/events/keyset"
        assert request.url.params["series_id"] == "3"
        day = request.url.params["event_date"]
        events = [current_event, derived_event] if day == "2026-08-05" else [previous_live_event]
        return httpx.Response(200, json={"events": events, "next_cursor": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        candidates = await fetch_mlb_daily_markets(
            client,
            Settings(gamma_url="https://gamma.test"),
            now=datetime(2026, 8, 5, 16, 0, tzinfo=UTC),
        )

    assert {candidate.condition_id for candidate in candidates} == {
        "moneyline",
        "spread",
        "total",
        "team-total",
        "previous-total",
    }
    assert all(candidate.category == "sports" for candidate in candidates)
    assert all(candidate.event_slug.startswith("mlb-") for candidate in candidates)
    assert all("first-five-winner" not in candidate.event_slug for candidate in candidates)


@pytest.mark.asyncio
async def test_fetch_resolution_falls_back_to_event_slug():
    class Response:
        def __init__(self, payload, status_code=200):
            self.payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    client = AsyncMock()
    client.get = AsyncMock(
        side_effect=[
            Response(
                [
                    {
                        "conditionId": "0xabc",
                        "closed": False,
                        "outcomes": '["Up", "Down"]',
                        "outcomePrices": '["0.98", "0.02"]',
                    }
                ]
            ),
            Response(
                {
                    "slug": "btc-updown-5m-test",
                    "markets": [
                        {
                            "conditionId": "0xabc",
                            "closed": True,
                            "outcomes": '["Up", "Down"]',
                            "outcomePrices": '["0", "1"]',
                        }
                    ],
                }
            ),
        ]
    )

    resolution = await fetch_resolution(
        client,
        "0xabc",
        gamma_url="https://gamma.test",
        event_slug="btc-updown-5m-test",
    )

    assert resolution == {"closed": True, "payouts": {"Up": 0.0, "Down": 1.0}}
    assert client.get.await_count == 2


@pytest.mark.asyncio
async def test_fetch_resolution_falls_back_to_clob_for_retired_sports_prop():
    class Response:
        def __init__(self, payload, status_code=200):
            self.payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    client = AsyncMock()
    client.get = AsyncMock(
        side_effect=[
            Response([]),
            Response({"slug": "match", "closed": True, "markets": []}),
            Response(
                {
                    "condition_id": "0xprop",
                    "closed": True,
                    "tokens": [
                        {"outcome": "Over", "price": 1, "winner": True},
                        {"outcome": "Under", "price": 0, "winner": False},
                    ],
                }
            ),
        ]
    )

    resolution = await fetch_resolution(
        client,
        "0xprop",
        gamma_url="https://gamma.test",
        clob_url="https://clob.test",
        event_slug="match",
    )

    assert resolution == {"closed": True, "payouts": {"Over": 1.0, "Under": 0.0}}
    assert client.get.await_count == 3
    assert client.get.await_args_list[-1].args[0] == "https://clob.test/markets/0xprop"


@pytest.mark.asyncio
async def test_legacy_open_resolution_does_not_scan_large_event_window():
    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return [
                {
                    "conditionId": "0xlegacy",
                    "closed": False,
                    "outcomes": '["Up", "Down"]',
                    "outcomePrices": '["0.99", "0.01"]',
                }
            ]

    client = AsyncMock()
    client.get = AsyncMock(return_value=Response())

    resolution = await fetch_resolution(
        client,
        "0xlegacy",
        gamma_url="https://gamma.test",
        opened_ts=100,
    )

    assert resolution == {"closed": False, "payouts": {"Up": 0.99, "Down": 0.01}}
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_sports_only_uses_exact_watchlist_event():
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/events/slug/arsenal-girona":
            return httpx.Response(
                200,
                json={
                    "slug": "arsenal-girona",
                    "title": "Arsenal FC vs Girona FC",
                    "markets": [
                        {
                            "conditionId": "0xwatched",
                            "question": "Total Goals Over 0.5",
                            "slug": "arsenal-girona-total-05",
                            "outcomes": ["Over", "Under"],
                            "clobTokenIds": ["over-token", "under-token"],
                        }
                    ],
                },
            )
        if request.url.path == "/events":
            return httpx.Response(200, json=[])
        return httpx.Response(500, json={"unexpected": request.url.path})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        candidates = await fetch_active_markets(
            client,
            Settings(gamma_url="https://gamma.test", sports_manual_only=True),
            [{"id": "watch-1", "query": "arsenal-girona", "slug": "arsenal-girona"}],
        )

    assert "/markets" not in requested_paths
    assert {candidate.token_id for candidate in candidates} == {"over-token", "under-token"}
    assert all(candidate.category == "sports" for candidate in candidates)
    assert all(candidate.watchlist_ids == ("watch-1",) for candidate in candidates)


@pytest.mark.asyncio
async def test_manual_sports_event_expands_more_markets_sibling():
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/events/slug/queretaro-tigres":
            return httpx.Response(
                200,
                json={
                    "slug": "queretaro-tigres",
                    "title": "Querétaro FC vs. Tigres de la UANL",
                    "gameId": 90112673,
                    "sport": {"sport": "mex"},
                    "teams": [{"name": "Querétaro FC"}, {"name": "Tigres"}],
                    "markets": [],
                },
            )
        if request.url.path == "/events/slug/queretaro-tigres-more-markets":
            return httpx.Response(
                200,
                json={
                    "slug": "queretaro-tigres-more-markets",
                    "title": "Querétaro FC vs. Tigres de la UANL - More Markets",
                    "markets": [
                        {
                            "conditionId": "0xover05",
                            "question": "Querétaro FC vs. Tigres de la UANL: O/U 0.5",
                            "slug": "queretaro-tigres-total-0pt5",
                            "outcomes": ["Over", "Under"],
                            "clobTokenIds": ["over-token", "under-token"],
                        }
                    ],
                },
            )
        if request.url.path == "/events":
            return httpx.Response(200, json=[])
        return httpx.Response(500, json={"unexpected": request.url.path})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        candidates = await fetch_active_markets(
            client,
            Settings(gamma_url="https://gamma.test", sports_manual_only=True),
            [{"id": "watch-1", "query": "queretaro-tigres", "slug": "queretaro-tigres"}],
        )

    assert "/events/slug/queretaro-tigres-more-markets" in requested_paths
    assert {candidate.token_id for candidate in candidates} == {"over-token", "under-token"}
    assert all(candidate.event_slug == "queretaro-tigres" for candidate in candidates)


@pytest.mark.asyncio
async def test_closed_watched_event_is_reported_for_removal():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/events/slug/finished-match":
            return httpx.Response(200, json={"slug": "finished-match", "closed": True})
        if request.url.path == "/events":
            return httpx.Response(200, json=[])
        return httpx.Response(500)

    terminal_ids: set[str] = set()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        candidates = await fetch_active_markets(
            client,
            Settings(gamma_url="https://gamma.test", sports_manual_only=True),
            [{"id": "watch-finished", "query": "finished-match", "slug": "finished-match"}],
            terminal_watch_ids=terminal_ids,
        )

    assert candidates == []
    assert terminal_ids == {"watch-finished"}


@pytest.mark.asyncio
async def test_discovery_backs_off_when_gamma_is_unavailable():
    from snipe_bot.polymarket import MarketDiscovery

    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("offline"))
    discovery = MarketDiscovery(refresh_seconds=10.0)
    discovery.set_watchlist([{"id": "watch-1", "slug": "atlas-monterrey"}])
    settings = Settings(
        gamma_url="https://gamma.test",
        sports_manual_only=True,
    )

    first = await discovery.fetch(client, settings)
    second = await discovery.fetch(client, settings)

    assert first == second == []
    assert client.get.await_count == 1


def test_discovery_keeps_existing_manual_match_when_watchlist_changes():
    from snipe_bot.polymarket import MarketDiscovery

    discovery = MarketDiscovery(refresh_seconds=10.0)
    discovery._initialized = True
    discovery._updated_at = 123.0
    discovery._watchlist = [{"id": "watch-1", "slug": "atlas-monterrey"}]
    discovery._candidates = [
        MarketCandidate(
            condition_id="0xatlas",
            token_id="atlas-over",
            outcome="Over",
            title="Atlas FC vs CF Monterrey — O/U 0.5",
            slug="atlas-total",
            event_slug="atlas-monterrey",
            category="sports",
            watchlist_ids=("watch-1",),
        )
    ]

    discovery.set_watchlist(
        [
            {"id": "watch-1", "slug": "atlas-monterrey"},
            {"id": "watch-2", "slug": "leon-pachuca"},
        ]
    )

    assert [candidate.event_slug for candidate in discovery._candidates] == ["atlas-monterrey"]
    assert discovery._merge_with_cached_watchlist([]) == discovery._candidates
    assert discovery._initialized is True
    assert discovery._updated_at == float("-inf")
    assert discovery._watch_refresh_due() is True
