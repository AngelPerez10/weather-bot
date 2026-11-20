from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

SIGNAL_FIELDS = (
    "signal_id", "market_id", "token_id", "title", "city", "target_date", "outcome",
    "generated_at", "model_probability", "raw_model_probability", "market_mid_probability",
    "ask_price", "net_edge", "allowed", "reasons", "station_id", "observed_extreme",
    "observed_unit", "model_version", "taker_fee_rate", "first_mover_tier",
    "probabilistic_entry", "sealed_maker_entry", "hold_to_resolution_entry",
    "single_source_monotonic_entry", "calibration_samples", "weather_age_seconds", "tz",
    "weather_observed_at", "observation_source", "provider_delay_seconds", "detection_delay_seconds",
    "observation_to_receive_seconds", "decision_after_receive_seconds",
)


class PaperDecisionJournal:
    """Durable hourly samples from all evaluated tokens and completed trades."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def append(
        self,
        signals: Sequence[dict[str, object]],
        fills: Sequence[dict[str, object]],
        revision: str,
    ) -> None:
        await asyncio.to_thread(self._append, signals, fills, revision)

    def _append(
        self,
        signals: Sequence[dict[str, object]],
        fills: Sequence[dict[str, object]],
        revision: str,
    ) -> None:
        rows = []
        for record in signals:
            row = record.get("payload")
            if not isinstance(row, dict) or not row.get("token_id") or not row.get("generated_at"):
                continue
            at = datetime.fromisoformat(str(row["generated_at"])).astimezone(UTC)
            hour = at.replace(minute=0, second=0, microsecond=0).isoformat()
            payload = {key: row.get(key) for key in SIGNAL_FIELDS}
            payload["runtime_revision"] = revision
            rows.append((str(row["token_id"]), hour, int(row.get("allowed") is True), revision,
                         json.dumps(payload, ensure_ascii=False, separators=(",", ":"))))
        closed = [
            (str(row["trade_id"]), json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            for item in fills if isinstance(row := item.get("payload"), dict) and row.get("trade_id")
        ]
        if not rows and not closed:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS decisions ("
                "token TEXT, hour TEXT, allowed INTEGER, revision TEXT, payload TEXT NOT NULL, "
                "PRIMARY KEY(token, hour, allowed, revision))"
            )
            connection.execute("CREATE TABLE IF NOT EXISTS closures (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            connection.executemany("INSERT OR IGNORE INTO decisions VALUES (?, ?, ?, ?, ?)", rows)
            connection.executemany("INSERT OR IGNORE INTO closures VALUES (?, ?)", closed)

    def read_signals(self) -> Iterator[dict[str, object]]:
        return self._read("SELECT payload FROM decisions ORDER BY hour")

    def read_trades(self) -> Iterator[dict[str, object]]:
        return self._read("SELECT payload FROM closures")

    def _read(self, query: str) -> Iterator[dict[str, object]]:
        if self.path.is_file():
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                for (payload,) in connection.execute(query):
                    yield json.loads(payload)
