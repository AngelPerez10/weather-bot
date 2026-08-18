"""Reset the paper/shadow aggregate and its derived audit rows.

This intentionally does not touch market, weather, or resolution data.  It
starts a fresh simulation with the configured bankroll and an empty portfolio.
Run it only while the service is stopped so the next cycle cannot overwrite
the reset state.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import create_async_engine

from weather_trader.database.repository import normalize_async_database_url
from weather_trader.database.schema import metadata


async def reset() -> None:
    url = os.environ["WEATHER_TRADER_DATABASE_URL"]
    # The service accepts provider-style ``postgresql://`` URLs and normalizes
    # them to the installed asyncpg driver. Keep the maintenance script on the
    # same path; the reset environment does not include psycopg2.
    engine = create_async_engine(normalize_async_database_url(url))
    try:
        audit = metadata.tables
        now = datetime.now(UTC)
        bankroll = Decimal(os.getenv("WEATHER_TRADER_PAPER_BANKROLL", "300"))
        state = {
            "cash": str(bankroll),
            "realized_pnl": "0",
            "high_water_realized_profit": "0",
            "wins": 0,
            "losses": 0,
            "fills_today": 0,
            "account": {},
            "orders": [],
            "positions": [],
            "closed_trades": [],
        }
        async with engine.begin() as connection:
            # Derived paper evidence is safe to clear; discovery and weather
            # history remain intact for diagnostics and future cycles.
            for name in ("signals", "orders", "fills", "positions"):
                await connection.execute(delete(audit[name]))
            await connection.execute(
                update(audit["risk_snapshots"])
                .where(audit["risk_snapshots"].c.id == "paper-account-v1")
                .values(recorded_at=now, payload=state)
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(reset())
