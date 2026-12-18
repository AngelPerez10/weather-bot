"""Durable experiment ledger. This database has no portfolio or order tables."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Trial(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    market_id: str
    token_id: str
    side: Literal["No", "Yes"]
    station: str
    rule_hash: str
    started: datetime
    observed: datetime
    received: datetime
    seconds: Literal[0, 2, 5, 20]
    due: datetime
    state: Literal["waiting", "submitted", "missed", "filled", "settled"] = "waiting"
    reason: str | None = None
    quoted: datetime | None = None
    ask: Decimal | None = None
    depth: Decimal = Decimal(0)
    requested: Decimal = Decimal(0)
    executed: datetime | None = None
    shares: Decimal = Decimal(0)
    cost: Decimal = Decimal(0)
    fees: Decimal = Decimal(0)
    pnl: Decimal | None = None
    settled: datetime | None = None
    latency_ms: int = Field(ge=0)

    @property
    def key(self) -> tuple[str, int]:
        return self.market_id, self.seconds


class ConfirmationStore:
    """Update only changed records. Retain full history on disk, 30 days in RAM."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self, now: datetime) -> list[Trial]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS confirmation_trials ("
                "market TEXT NOT NULL, delay INTEGER NOT NULL, started TEXT NOT NULL, "
                "status TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (market, delay))"
            )
            cutoff = (now.astimezone(UTC) - timedelta(days=30)).isoformat()
            rows = db.execute(
                "SELECT payload FROM confirmation_trials WHERE started >= ? "
                "OR status IN ('waiting','submitted','filled')",
                (cutoff,),
            )
            return [Trial.model_validate_json(row[0]) for row in rows]

    def save(self, trials: list[Trial]) -> None:
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.executemany(
                "INSERT INTO confirmation_trials(market,delay,started,status,payload) "
                "VALUES (?,?,?,?,?) ON CONFLICT(market,delay) DO UPDATE SET "
                "status=excluded.status, payload=excluded.payload",
                [
                    (
                        t.market_id,
                        t.seconds,
                        t.started.astimezone(UTC).isoformat(),
                        t.state,
                        t.model_dump_json(),
                    )
                    for t in trials
                ],
            )
