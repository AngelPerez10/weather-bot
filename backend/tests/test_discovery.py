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
