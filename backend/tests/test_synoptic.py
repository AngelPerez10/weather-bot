from datetime import UTC, datetime
from decimal import Decimal

import httpx

from weather_trader.weather import SynopticObservationProvider


async def test_synoptic_exchanges_key_for_token_and_parses_batched_stations() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/auth"):
            assert request.url.params["apikey"] == "secret-key"
            return httpx.Response(200, json={"TOKEN": "session-token"})
        assert request.url.path.endswith("/stations/latest")
        assert request.url.params["token"] == "session-token"
        assert set(request.url.params["stid"].split(",")) == {"KDEN", "KJFK"}
        return httpx.Response(
            200,
            json={
                "SUMMARY": {"RESPONSE_MESSAGE": "OK"},
                "STATION": [
                    {
                        "STID": "KDEN",
                        "OBSERVATIONS": {
                            "air_temp_value_1": {
                                "value": 26.1,
                                "date_time": "2026-08-30T05:55:00Z",
                            }
                        },
                    },
                    {
                        "STID": "KJFK",
                        "OBSERVATIONS": {
                            "air_temp_value_1": {
                                "value": 22.0,
                                "date_time": "2026-08-30T05:50:00Z",
                            }
                        },
                    },
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = SynopticObservationProvider("secret-key", client=client)
        observations = await provider.latest_observations_for_stations(
            ["KDEN", "KJFK"]
        )

    # One auth call plus one batched data call -- never one request per station.
    assert len(requests) == 2
    assert {item.station_id for item in observations} == {"KDEN", "KJFK"}
    kden = next(item for item in observations if item.station_id == "KDEN")
    assert kden.temperature_celsius == Decimal("26.1")
    assert kden.observed_at == datetime(2026, 8, 30, 5, 55, tzinfo=UTC)
    assert kden.source == "synoptic_data"
    assert "secret-key" not in (kden.raw_report or "")
    assert "session-token" not in (kden.raw_report or "")


async def test_synoptic_re_exchanges_token_once_on_401() -> None:
    token_calls = 0
    data_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, data_calls
        if request.url.path.endswith("/auth"):
            token_calls += 1
            return httpx.Response(200, json={"TOKEN": f"token-{token_calls}"})
        data_calls += 1
        if request.url.params["token"] == "token-1":
            return httpx.Response(401)
        return httpx.Response(
            200,
            json={
                "STATION": [
                    {
                        "STID": "KDEN",
                        "OBSERVATIONS": {
                            "air_temp_value_1": {
                                "value": 20,
                                "date_time": "2026-08-30T06:00:00Z",
                            }
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = SynopticObservationProvider("secret-key", client=client)
        observations = await provider.latest_observations_for_stations(["KDEN"])

    assert token_calls == 2
    assert data_calls == 2
    assert len(observations) == 1


async def test_synoptic_omits_stations_the_free_tier_does_not_cover() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth"):
            return httpx.Response(200, json={"TOKEN": "session-token"})
        # A station the account cannot see is simply absent from the reply,
        # not an error -- exactly what the free US-only tier does.
        return httpx.Response(200, json={"STATION": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = SynopticObservationProvider("secret-key", client=client)
        try:
            await provider.latest_observations_for_stations(["RCSS"])
        except Exception as error:
            assert type(error).__name__ == "WeatherProviderError"
        else:
            raise AssertionError("expected a WeatherProviderError for zero coverage")
