import httpx

from weather_trader.domain.models import Observation, StationMetadata
from weather_trader.weather import ResolutionSourceVerifier, StationValidator


class MatchingProvider:
    async def latest_observation(self, station_id: str) -> Observation:
        raise NotImplementedError

    async def observations_for_day(
        self, station_id: str, local_date: object
    ) -> list[Observation]:
        raise NotImplementedError

    async def station_metadata(self, station_id: str) -> StationMetadata:
        return StationMetadata(station_id=station_id, name="Station")


async def test_source_verifier_accepts_only_allowlisted_accessible_exact_source() -> (
    None
):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(206))
    )
    verifier = ResolutionSourceVerifier(frozenset({"official.example"}), client)
    assert (await verifier.verify("https://official.example/daily")).accessible is True
    rejected = await verifier.verify("https://secondary.example/data")
    assert rejected.reason == "resolution_source_host_not_allowed"
    await client.aclose()


async def test_station_validator_requires_exact_identifier() -> None:
    result = await StationValidator().validate(MatchingProvider(), "KJFK")
    assert result.valid is True
