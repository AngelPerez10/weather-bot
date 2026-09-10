from sqlalchemy import func, select

from weather_trader.database import (
    Database,
    DiscoveryRepository,
    PaperRepository,
    metadata,
)
from weather_trader.database.repository import normalize_async_database_url
from weather_trader.database.schema import markets, rule_versions
from weather_trader.discovery.service import MarketDiscoveryService
from weather_trader.resolution_rules import ResolutionRulesParser


def test_normalize_provider_postgresql_url_to_asyncpg() -> None:
    assert (
        normalize_async_database_url("postgresql://user:pass@db.example/test")
        == "postgresql+asyncpg://user:pass@db.example/test"
    )
    assert (
        normalize_async_database_url("postgres://user:pass@db.example/test")
        == "postgresql+asyncpg://user:pass@db.example/test"
    )
    assert normalize_async_database_url("sqlite+aiosqlite:///:memory:") == (
        "sqlite+aiosqlite:///:memory:"
    )


def _row(description: str) -> tuple[object, object]:
    event = {
        "id": "event-1",
        "title": "Highest temperature in Shanghai on August 7?",
        "description": "",
        "markets": [
            {
                "id": "market-1",
                "question": "Will the highest temperature in Shanghai be 35°C on August 7?",
                "description": description,
                "resolutionSource": "https://www.wunderground.com/history/daily/cn/shanghai/ZSPD",
                "conditionId": "condition",
                "slug": "test",
                "outcomes": '["Yes", "No"]',
                "clobTokenIds": '["yes-token", "no-token"]',
                "enableOrderBook": True,
                "acceptingOrders": True,
                "restricted": False,
            }
        ],
    }
    return MarketDiscoveryService(ResolutionRulesParser()).parse_events([event])[0]


async def test_rule_change_is_persisted_and_forces_no_trade() -> None:
    database = Database("sqlite+aiosqlite:///:memory:")
    try:
        async with database.engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
        repository = DiscoveryRepository(database.sessions)
        await repository.upsert(
            [_row("ZSPD reports degrees Celsius to whole degrees Celsius.")]
        )
        await repository.upsert(
            [
                _row(
                    "ZSPD reports degrees Celsius to whole degrees Celsius. Revised rule."
                )
            ]
        )
        async with database.sessions() as session:
            status = await session.scalar(
                select(markets.c.status).where(markets.c.market_id == "market-1")
            )
            versions = await session.scalar(
                select(func.count()).select_from(rule_versions)
            )
        assert status == "NO_TRADE"
        assert versions == 2
    finally:
        await database.close()


async def test_paper_save_chunks_a_backlog_larger_than_the_bind_parameter_limit() -> None:
    # A flush that merges a long outage backlog can carry far more rows than a
    # single INSERT's 32767 bound parameters allow; save() must split it.
    row_count = PaperRepository._UPSERT_CHUNK_ROWS * 2 + 37
    database = Database("sqlite+aiosqlite:///:memory:")
    try:
        async with database.engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
        repository = PaperRepository(database.sessions)
        signals = [
            {"id": f"paper-latest-{i}", "payload": {"n": i}} for i in range(row_count)
        ]
        await repository.save(
            state=None, signals=signals, orders=[], positions=[], fills=[]
        )
        # Re-run to prove the on-conflict path also chunks cleanly.
        await repository.save(
            state=None, signals=signals, orders=[], positions=[], fills=[]
        )
        async with database.sessions() as session:
            stored = await session.scalar(
                select(func.count()).select_from(metadata.tables["signals"])
            )
        assert stored == row_count
    finally:
        await database.close()
