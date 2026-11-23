from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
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
    """Durable hourly samples from all evaluated tokens and completed trades.

    One row per token per hour is ~1.4 KB and ~1,900 tokens are evaluated, so
    the file grew ~65 MB per running day and was never pruned (2026-11-23).
    Rejected samples older than ``rejected_retention`` are THINNED, not wiped:
    calibration needs weeks of history, so each old token keeps its favoured
    side (model probability >= 0.5, the side the report scores), one sample
    every six UTC hours plus its latest sample. That is ~1/12 of the rows.
    Authorized samples and closed trades are tiny and always kept. A first
    version deleted every old rejected row and wiped 2026-11-20's samples.
    """

    def __init__(
        self,
        path: Path,
        *,
        rejected_retention: timedelta = timedelta(hours=72),
        rejected_max_age: timedelta = timedelta(days=60),
        prune_interval: timedelta = timedelta(hours=6),
    ) -> None:
        self.path = path
        self._rejected_retention = rejected_retention
        self._rejected_max_age = rejected_max_age
        self._prune_interval = prune_interval
        self._last_pruned_at: datetime | None = None
        self.pruned_rows = 0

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
        self.prune()

    def prune(self, now: datetime | None = None) -> int:
        """Delete expired rejected samples and compact; at most every interval."""

        now = now or datetime.now(UTC)
        if (
            self._last_pruned_at is not None
            and now - self._last_pruned_at < self._prune_interval
        ) or not self.path.is_file():
            return 0
        self._last_pruned_at = now
        cutoff = (now - self._rejected_retention).replace(
            minute=0, second=0, microsecond=0
        )
        with closing(sqlite3.connect(self.path)) as connection:
            with connection:
                deleted = connection.execute(
                    """
                    DELETE FROM decisions
                    WHERE allowed = 0 AND hour < :cutoff AND (
                        CAST(COALESCE(json_extract(payload, '$.model_probability'), '0')
                             AS REAL) < 0.5
                        OR (
                            CAST(substr(hour, 12, 2) AS INTEGER) % 6 != 0
                            AND EXISTS (
                                SELECT 1 FROM decisions AS later
                                WHERE later.token = decisions.token
                                  AND later.hour > decisions.hour
                            )
                        )
                    )
                    """,
                    {"cutoff": cutoff.isoformat()},
                ).rowcount
                deleted += connection.execute(
                    "DELETE FROM decisions WHERE allowed = 0 AND hour < ?",
                    ((now - self._rejected_max_age).isoformat(),),
                ).rowcount
            if deleted:
                # SQLite keeps freed pages; VACUUM gives the space back.
                connection.execute("VACUUM")
        self.pruned_rows += max(0, deleted)
        return max(0, deleted)

    def read_signals(self) -> Iterator[dict[str, object]]:
        return self._read("SELECT payload FROM decisions ORDER BY hour")

    def read_trades(self) -> Iterator[dict[str, object]]:
        return self._read("SELECT payload FROM closures")

    def _read(self, query: str) -> Iterator[dict[str, object]]:
        if self.path.is_file():
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                for (payload,) in connection.execute(query):
                    yield json.loads(payload)
