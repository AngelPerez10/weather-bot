from datetime import UTC, datetime
from decimal import Decimal

import httpx

from weather_trader.config import Settings
from weather_trader.weather import TgftpObservationProvider


BODY = (
    "2026/08/28 15:30\n"
    "RCSS 281530Z 11004KT 9999 FEW020 SCT200 28/25 Q1002 RMK A2959 T02830251\n"
)


def _provider(handler: object, **kwargs: object) -> TgftpObservationProvider:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    client = httpx.AsyncClient(
        transport=transport, base_url="https://tgftp.nws.noaa.gov"
    )
    return TgftpObservationProvider(client=client, **kwargs)  # type: ignore[arg-type]


async def test_tgftp_decodes_the_tenths_group_and_the_header_timestamp() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=BODY, headers={"Last-Modified": "Fri, 28 Aug 2026 15:39:16 GMT"}
        )

    provider = _provider(handler)
    observations = await provider.latest_observations_for_stations(["rcss"])

    assert len(observations) == 1
    observation = observations[0]
    # The whole-degree group says 28; only the RMK tenths distinguish 28.3 from
    # the bucket edge, so the precise group has to win.
    assert observation.temperature_celsius == Decimal("28.3")
    assert observation.observed_at == datetime(2026, 8, 28, 15, 30, tzinfo=UTC)
    assert observation.provider_received_at == datetime(
        2026, 8, 28, 15, 39, 16, tzinfo=UTC
    )
    assert observation.source == "nws_tgftp_metar"
    await provider.aclose()


async def test_unchanged_station_is_still_reported_from_cache() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("If-Modified-Since"))
        if len(seen) == 1:
            return httpx.Response(
                200,
                text=BODY,
                headers={"Last-Modified": "Fri, 28 Aug 2026 15:39:16 GMT"},
            )
        return httpx.Response(304)

    provider = _provider(handler)
    first = await provider.latest_observations_for_stations(["RCSS"])
    second = await provider.latest_observations_for_stations(["RCSS"])

    # A 304 still proves the feed answered, so the report must come back rather
    # than vanish - otherwise the runtime would read the station as unconfirmed.
    assert len(second) == 1
    assert second[0].raw_report == first[0].raw_report
    assert first[0].hourly_report is True
    assert second[0].observed_at == first[0].observed_at
    assert second[0].received_at >= first[0].received_at
    assert seen[1] == "Fri, 28 Aug 2026 15:39:16 GMT"
    await provider.aclose()


def test_unmetered_fast_lane_polls_at_the_floor_instead_of_a_daily_budget() -> None:
    provider = TgftpObservationProvider(station_limit=12)

    # No vendor quota to divide, so the runtime's budget-derived interval must
    # collapse and leave the configured floor in charge.
    assert provider.daily_request_budget is None
    assert provider.requests_per_refresh(12) == 12
    assert provider.station_limit == 12
    assert Settings(execution_mode="paper").tgftp_enabled is True
