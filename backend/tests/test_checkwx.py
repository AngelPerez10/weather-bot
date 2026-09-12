from datetime import UTC, datetime
from decimal import Decimal

import httpx

from weather_trader.weather import CheckWxObservationProvider


async def test_checkwx_batches_latest_metars_and_preserves_raw_precision() -> None:
    calls: list[str] = []
    station_ids = [f"KAA{chr(65 + index)}" for index in range(26)]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "secret"
        assert request.url.path.endswith("/short")
        encoded_ids = request.url.path.removeprefix("/v2/metar/").removesuffix("/short")
        calls.append(encoded_ids)
        return httpx.Response(
            200,
            json={
                "results": len(encoded_ids.split(",")),
                "data": [
                    {
                        "icao": station_id,
                        "observed": "2026-08-20T05:00:00Z",
                        "raw_text": (
                            f"METAR {station_id} 200500Z 00000KT 10SM CLR "
                            "16/10 A3000 RMK T01560100"
                        ),
                    }
                    for station_id in encoded_ids.split(",")
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://test"
    ) as client:
        provider = CheckWxObservationProvider("secret", client=client)
        observations = await provider.latest_observations_for_stations(station_ids)

    assert len(calls) == 2
    assert all(len(call.split(",")) <= 25 for call in calls)
    assert len(observations) == 26
    assert observations[0].temperature_celsius == Decimal("15.6")
    assert observations[0].hourly_report is True
    assert observations[0].observed_at == datetime(2026, 8, 20, 5, tzinfo=UTC)
    assert observations[0].source == "checkwx_metar"
    assert provider.request_count == 2


def test_checkwx_decodes_negative_whole_degree_fallback() -> None:
    assert CheckWxObservationProvider._temperature_celsius(
        "METAR CYXY 200500Z 00000KT 10SM CLR M07/M10 A3000"
    ) == Decimal(-7)
