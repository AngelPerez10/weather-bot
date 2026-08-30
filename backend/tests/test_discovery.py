from weather_trader.discovery.service import MarketDiscoveryService
from weather_trader.resolution_rules import ResolutionRulesParser


def test_discovery_rejects_restricted_market_and_keeps_audit_data() -> None:
    events = [
        {
            "id": "event-1",
            "slug": "highest-temperature-in-shanghai-on-august-7",
            "title": "Highest temperature in Shanghai on August 7?",
            "description": "",
            "markets": [
                {
                    "id": "market-1",
                    "question": "Will the highest temperature in Shanghai be 35°C on August 7?",
                    "description": "Temperature at Shanghai Pudong International Airport Station ZSPD in degrees Celsius. The source measures temperatures to whole degrees Celsius.",
                    "resolutionSource": "https://www.wunderground.com/history/daily/cn/shanghai/ZSPD",
                    "conditionId": "condition",
                    "slug": "highest-temperature-in-shanghai-on-august-7-35c",
                    "outcomes": '["Yes", "No"]',
                    "clobTokenIds": '["yes-token", "no-token"]',
                    "enableOrderBook": True,
                    "acceptingOrders": True,
                    "restricted": True,
                }
            ],
        }
    ]
    rows = MarketDiscoveryService(ResolutionRulesParser()).parse_events(events)
    market, spec = rows[0]
    assert market.status == "NO_TRADE"
    assert "market_restricted" in market.no_trade_reasons
    assert market.outcomes[0].token_id == "yes-token"
    assert market.event_slug == "highest-temperature-in-shanghai-on-august-7"
    assert market.slug == "highest-temperature-in-shanghai-on-august-7-35c"
    assert spec.rules_hash == market.rule_hash


def test_discovery_isolates_mismatched_outcome_tokens() -> None:
    event = {
        "id": "event-1",
        "title": "Highest temperature in Chicago on August 7?",
        "markets": [
            {
                "id": "market-1",
                "question": "Will the highest temperature in Chicago be 90 degrees Fahrenheit on August 7?",
                "description": "KORD reports degrees Fahrenheit to whole degrees.",
                "conditionId": "condition",
                "slug": "mismatched-outcomes",
                "outcomes": '["Yes", "No"]',
                "clobTokenIds": '["yes-token"]',
                "enableOrderBook": True,
                "acceptingOrders": True,
            }
        ],
    }

    market, _ = MarketDiscoveryService(ResolutionRulesParser()).parse_events([event])[0]

    assert market.status == "NO_TRADE"
    assert market.outcomes[0].token_id == "yes-token"
    assert "outcome_token_mismatch" in market.no_trade_reasons


def _timeseries_events() -> list[dict]:
    return [
        {
            "id": "event-2",
            "slug": "lowest-temperature-in-houston-on-august-29",
            "title": "Lowest temperature in Houston on August 29?",
            "description": "",
            "markets": [
                {
                    "id": "market-2",
                    "question": (
                        "Will the lowest temperature in Houston be 22°C on August 29?"
                    ),
                    "description": (
                        "Lowest temperature recorded by NOAA at the William P. Hobby "
                        "Airport Station KHOU in degrees Celsius on 29 Aug '26. "
                        "Available here: https://www.weather.gov/wrh/timeseries?site=khou "
                        "The source measures temperatures to whole degrees Celsius."
                    ),
                    "resolutionSource": "https://www.weather.gov/wrh/timeseries?site=khou",
                    "conditionId": "condition",
                    "slug": "lowest-temperature-in-houston-on-august-29-22c",
                    "outcomes": '["Yes", "No"]',
                    "clobTokenIds": '["yes-token", "no-token"]',
                    "enableOrderBook": True,
                    "acceptingOrders": True,
                    "restricted": False,
                }
            ],
        }
    ]


def test_unverified_resolution_source_stays_unverified() -> None:
    """With no health check behind it, a source must not be trusted."""

    service = MarketDiscoveryService(
        ResolutionRulesParser(
            allowed_source_hosts=frozenset({"www.weather.gov"})
        )
    )
    _, spec = service.parse_events(_timeseries_events())[0]

    assert "primary_source_unverified" in spec.ambiguities
    assert "resolution_source_host_not_allowed" not in spec.ambiguities


def test_verified_resolution_source_clears_the_unverified_flag() -> None:
    """A URL the health check proved reachable drops the unverified ambiguity."""

    service = MarketDiscoveryService(
        ResolutionRulesParser(
            allowed_source_hosts=frozenset({"www.weather.gov"})
        )
    )
    verified = frozenset({"https://www.weather.gov/wrh/timeseries?site=khou"})
    _, spec = service.parse_events(_timeseries_events(), verified)[0]

    assert "primary_source_unverified" not in spec.ambiguities
    assert "resolution_source_host_not_allowed" not in spec.ambiguities


def test_verifying_a_different_url_does_not_vouch_for_this_market() -> None:
    """Verification is per URL: another station's proof must not carry over."""

    service = MarketDiscoveryService(
        ResolutionRulesParser(
            allowed_source_hosts=frozenset({"www.weather.gov"})
        )
    )
    verified = frozenset({"https://www.weather.gov/wrh/timeseries?site=kord"})
    _, spec = service.parse_events(_timeseries_events(), verified)[0]

    assert "primary_source_unverified" in spec.ambiguities
