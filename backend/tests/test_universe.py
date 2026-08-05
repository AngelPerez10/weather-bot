from snipe_bot.universe import classify_market


def test_crypto_updown_titles_are_rejected():
    assert classify_market(
        "Bitcoin Up or Down - 5 min",
        "btc-updown",
        "btc-updown",
    ) == "reject"


def test_supported_crypto_assets_updown_rejected():
    for asset in ("Bitcoin", "Ethereum", "Solana", "XRP"):
        assert classify_market(f"{asset} Up or Down", asset.casefold() + "-updown", asset.casefold()) == "reject"


def test_sports_nba():
    assert classify_market("Ace Bailey: Points O/U 16.5", "nba-...", "nba-tor-uta-2026-03-23") == "sports"


def test_reject_weather():
    assert classify_market(
        "Highest temperature in NYC on July 31",
        "highest-temperature-in-nyc...",
        "highest-temperature-in-nyc...",
    ) == "reject"


def test_reject_long_horizon_sports_futures():
    assert classify_market(
        "Will the Pelicans win the 2027 NBA Finals?",
        "pelicans-win-2027-nba-finals",
        "nba-finals-2027",
    ) == "reject"
    assert classify_market(
        "Will the Miami Marlins win the 2026 World Series?",
        "marlins-win-2026-world-series",
        "mlb-world-series-2026",
    ) == "reject"
    assert classify_market(
        "Will the Lakers win the 2027 NBA title?",
        "lakers-win-2027-nba-title",
        "nba-futures-2027",
    ) == "reject"


def test_accept_same_day_sports_market():
    assert classify_market(
        "Thunder vs 76ers O/U 214.5",
        "nba-thunder-76ers-ou-214-5",
        "nba-thunder-76ers-2026-08-01",
    ) == "sports"


def test_accept_soccer_team_goal_market():
    assert classify_market(
        "Will Arsenal Football Club score over 0.5 goals?",
        "arsenal-over-0-5-goals",
        "arsenal-live",
    ) == "sports"


def test_accept_soccer_totals_child_market_names():
    assert classify_market(
        "Arsenal FC Totals 0.5",
        "arsenal-fc-totals-0-5",
        "arsenal-vs-girona-live",
    ) == "sports"
    assert classify_market(
        "Arsenal FC 1H Totals",
        "arsenal-fc-1h-totals-0-5",
        "arsenal-vs-girona-live",
    ) == "sports"
    assert classify_market(
        "First Team to Score",
        "arsenal-vs-girona-first-team-to-score",
        "arsenal-vs-girona-live",
    ) == "sports"
    assert classify_market(
        "Total 0.5",
        "arsenal-vs-girona-total-0-5",
        "arsenal-vs-girona-live",
    ) == "sports"


def test_reject_unrelated_word_containing_sports_abbreviation():
    assert classify_market(
        "Will annual inflation be 4.0% in July?",
        "will-annual-inflation-be-4-0-in-july",
        "annual-inflation-july",
    ) == "reject"


def test_reject_non_game_sports_futures():
    assert classify_market(
        "Will Byron Buxton be traded by the 2026 MLB Trade Deadline?",
        "will-byron-buxton-be-traded-by-the-2026-mlb-trade-deadline",
        "mlb-trade-deadline-2026",
    ) == "reject"
