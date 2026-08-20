from __future__ import annotations

import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


def async_url() -> str:
    value = os.environ["WEATHER_TRADER_DATABASE_URL"]
    if value.startswith("postgresql://"):
        return "postgresql+asyncpg://" + value.removeprefix("postgresql://")
    return value


async def main() -> None:
    engine = create_async_engine(async_url(), pool_pre_ping=True)
    counts: dict[str, int] = {}
    async with engine.begin() as connection:
        for table in ("orders", "positions", "fills"):
            count = await connection.scalar(text(f"SELECT count(*) FROM {table}"))
            counts[table] = int(count or 0)
            await connection.execute(text(f"DELETE FROM {table}"))
        signal_count = await connection.scalar(
            text("SELECT count(*) FROM signals WHERE id LIKE 'paper-%'")
        )
        counts["signals"] = int(signal_count or 0)
        await connection.execute(text("DELETE FROM signals WHERE id LIKE 'paper-%'"))
        await connection.execute(
            text("DELETE FROM risk_snapshots WHERE id = 'paper-account-v1'")
        )
    await engine.dispose()
    print(counts)


if __name__ == "__main__":
    asyncio.run(main())
