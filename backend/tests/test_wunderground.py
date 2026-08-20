from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from weather_trader.weather import WeatherUndergroundDailyProvider


@pytest.mark.asyncio
async def test_daily_observations_table_is_parsed_as_contractual_extrema() -> None:
    html = """
    <table class="observations-table">
      <tbody>
        <tr><td>9:00 AM</td><td class="temp">29 °C</td><td>25 °C</td></tr>
        <tr><td>10:00 AM</td><td class="temp temp-high">30 °C</td><td>25 °C</td></tr>
        <tr><td>11:00 AM</td><td class="temp temp-high">30 °C</td><td>26 °C</td></tr>
      </tbody>
    </table>
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/ZGSZ/date/2026-8-20")
        return httpx.Response(200, text=html, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = WeatherUndergroundDailyProvider(client=client)
    result = await provider.daily_extrema(
        source_url="https://www.wunderground.com/history/daily/cn/shenzhen/ZGSZ",
        station_id="ZGSZ",
        timezone="Asia/Shanghai",
        local_date=date(2026, 8, 20),
    )

    assert result.maximum_celsius == Decimal(30)
    assert result.minimum_celsius == Decimal(29)
    assert result.latest_observed_at == datetime(2026, 8, 20, 3, tzinfo=UTC)
    assert result.observation_count == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_non_wunderground_primary_source_is_rejected() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: None))
    provider = WeatherUndergroundDailyProvider(client=client)
    with pytest.raises(Exception, match="not a Weather Underground"):
        await provider.daily_extrema(
            source_url="https://example.test/history/daily/ZGSZ",
            station_id="ZGSZ",
            timezone="Asia/Shanghai",
            local_date=date(2026, 8, 20),
        )
    await provider.aclose()
    await client.aclose()
