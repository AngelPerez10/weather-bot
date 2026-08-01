from snipe_bot.universe import classify_market


def test_crypto_up_or_down():
    assert classify_market(
        "Bitcoin Up or Down - March 23, 9:20PM-9:25PM ET",
        "btc-updown-...",
        "btc-updown-...",
    ) == "crypto_updown"


def test_sports_nba():
    assert classify_market("Ace Bailey: Points O/U 16.5", "nba-...", "nba-tor-uta-2026-03-23") == "sports"


def test_reject_weather():
    assert classify_market(
        "Highest temperature in NYC on July 31",
        "highest-temperature-in-nyc...",
        "highest-temperature-in-nyc...",
    ) == "reject"
