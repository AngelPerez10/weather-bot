import json

from snipe_bot.polymarket import (
    MarketCandidate,
    market_to_candidates,
    parse_best_ask,
    parse_outcome_tokens,
    parse_resolution_from_market,
)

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
    candidates = market_to_candidates(UP_DOWN_MARKET)
    assert len(candidates) == 2
    assert candidates[0] == MarketCandidate(
        condition_id="0xdef456",
        token_id="333",
        outcome="Up",
        title="Bitcoin Up or Down - March 23, 9:20PM-9:25PM ET",
        slug="btc-updown-march-23",
        event_slug="btc-updown-march-23",
        category="crypto_updown",
    )
    assert candidates[1].outcome == "Down"
    assert candidates[1].category == "crypto_updown"


def test_market_to_candidates_sports():
    candidates = market_to_candidates(SPORTS_MARKET)
    assert len(candidates) == 2
    assert all(c.category == "sports" for c in candidates)
    assert candidates[0].outcome == "Over"
    assert candidates[0].event_slug == "nba-tor-uta-2026-03-23"


def test_market_to_candidates_rejects_weather():
    assert market_to_candidates(REJECT_MARKET) == []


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
