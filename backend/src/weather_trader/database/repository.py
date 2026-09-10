from __future__ import annotations

import ssl
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import bindparam, delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec, TradeStatus

from .schema import markets, outcomes, resolution_specs, rule_versions
from .schema import metadata as audit_metadata


def normalize_async_database_url(url: str) -> str:
    """Use the installed asyncpg driver for provider-style PostgreSQL URLs."""

    scheme, separator, remainder = url.partition("://")
    if separator and scheme.casefold() in {"postgres", "postgresql"}:
        return f"postgresql+asyncpg://{remainder}"
    return url


def _asyncpg_connect_args(async_url: str) -> dict[str, object]:
    """SSL settings asyncpg needs for a managed Postgres that mandates TLS.

    Unlike libpq (psycopg2), asyncpg does **not** negotiate SSL by default and
    ignores an `sslmode=` query parameter. Render flipped this database to
    *require* TLS on 2026-09-10, which surfaced as every connection failing with
    `InvalidAuthorizationSpecificationError: SSL/TLS required` until this was
    added. We encrypt but do not verify the certificate chain: Render fronts the
    database with an internal hostname and rotates the leaf cert, so
    `verify-full` would break on the next rotation for no security gain on a
    connection that is already inside their network.
    """

    if not async_url.startswith("postgresql+asyncpg://"):
        return {}
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return {"ssl": context}


class Database:
    """Owns the async SQLAlchemy 2 engine used by the control-plane repositories."""

    def __init__(self, url: str) -> None:
        async_url = normalize_async_database_url(url)
        self.engine: AsyncEngine = create_async_engine(
            async_url,
            connect_args=_asyncpg_connect_args(async_url),
            # The managed Postgres side (Render) silently drops idle
            # connections. pool_pre_ping is what actually covers that: it
            # validates on checkout and transparently replaces a dead
            # connection, at the cost of one cheap round trip.
            pool_pre_ping=True,
            # Was 180s, which also threw away connections that were in
            # constant use -- `pool_recycle` ages connections out by wall
            # clock, not by idleness, and the persistence worker drains its
            # queue continuously. Measured 2026-09-06 from the VPS: opening a
            # fresh connection to Render costs **p50 966ms, max 2.2s**, which
            # is most of the ~1s floor the persistence round trip could never
            # get under. Recycling every 3 minutes therefore bought nothing
            # pre_ping was not already providing and paid ~1s for it each
            # time, plus an extra roll of the dice on Render's intermittent
            # connection rejections (measured in bursts: 75% in one sample,
            # 0% in another 20-attempt sample minutes later).
            pool_recycle=1800,
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def close(self) -> None:
        await self.engine.dispose()

    async def reset_pool(self) -> None:
        """Discard every pooled connection without closing the engine.

        `pool_pre_ping` only catches disconnects its dialect recognizes as
        such; a Render-side reset that surfaces as
        `InvalidAuthorizationSpecificationError` (SSL required on a connection
        that used to negotiate fine) is not one of those, so a poisoned pool
        keeps handing out the same broken connections to every retry until
        something forces it to reconnect from scratch. This is that force --
        the async equivalent of `close()` but the engine stays usable
        immediately afterward (SQLAlchemy opens fresh connections on the next
        checkout), so callers do not need to reconstruct `Database`.
        """

        await self.engine.dispose()


class DiscoveryRepository:
    """Transactional market/rule persistence with rule-change trading invalidation."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def upsert(
        self, rows: Sequence[tuple[DiscoveredMarket, ResolutionSpec]]
    ) -> None:
        if not rows:
            return
        now = datetime.now(UTC)
        market_ids = [market.market_id for market, _ in rows]
        async with self._sessions.begin() as session:
            stored = await session.execute(
                select(markets.c.market_id, markets.c.rule_hash).where(
                    markets.c.market_id.in_(market_ids)
                )
            )
            stored_hashes = {market_id: rule_hash for market_id, rule_hash in stored}
            versions = await session.execute(
                select(rule_versions.c.market_id, rule_versions.c.rules_hash).where(
                    rule_versions.c.market_id.in_(market_ids)
                )
            )
            stored_versions = {
                (market_id, rule_hash) for market_id, rule_hash in versions
            }

            prepared = [
                self._invalidate_for_rule_change(
                    discovered,
                    spec,
                    discovered.market_id in stored_hashes
                    and stored_hashes[discovered.market_id] != discovered.rule_hash,
                )
                for discovered, spec in rows
            ]
            market_values = [
                {
                    "market_id": market.market_id,
                    "event_id": market.event_id,
                    "condition_id": market.condition_id,
                    "slug": market.slug,
                    "question": market.question,
                    "rule_hash": market.rule_hash,
                    "status": market.status.value,
                    "created_at": now,
                    "updated_at": now,
                }
                for market, _ in prepared
            ]
            new_markets = [
                values
                for values in market_values
                if values["market_id"] not in stored_hashes
            ]
            if new_markets:
                await session.execute(insert(markets), new_markets)

            existing_markets = [
                {
                    f"new_{key}": value
                    for key, value in values.items()
                    if key != "created_at"
                }
                for values in market_values
                if values["market_id"] in stored_hashes
            ]
            if existing_markets:
                await session.execute(
                    update(markets)
                    .where(markets.c.market_id == bindparam("new_market_id"))
                    .values(
                        event_id=bindparam("new_event_id"),
                        condition_id=bindparam("new_condition_id"),
                        slug=bindparam("new_slug"),
                        question=bindparam("new_question"),
                        rule_hash=bindparam("new_rule_hash"),
                        status=bindparam("new_status"),
                        updated_at=bindparam("new_updated_at"),
                    ),
                    existing_markets,
                )

            await session.execute(
                delete(outcomes).where(outcomes.c.market_id.in_(market_ids))
            )
            outcome_values = [
                {
                    "token_id": outcome.token_id,
                    "market_id": market.market_id,
                    "label": outcome.label,
                }
                for market, _ in prepared
                for outcome in market.outcomes
            ]
            if outcome_values:
                await session.execute(insert(outcomes), outcome_values)

            await session.execute(
                delete(resolution_specs).where(
                    resolution_specs.c.market_id.in_(market_ids)
                )
            )
            await session.execute(
                insert(resolution_specs),
                [
                    {
                        "market_id": market.market_id,
                        "rules_hash": resolution.rules_hash,
                        "original_rules": resolution.original_rules,
                        "payload": resolution.model_dump(mode="json"),
                        "trade_allowed": resolution.trade_allowed,
                    }
                    for market, resolution in prepared
                ],
            )

            new_versions = [
                {
                    "rules_hash": resolution.rules_hash,
                    "market_id": market.market_id,
                    "original_rules": resolution.original_rules,
                    "observed_at": now,
                }
                for market, resolution in prepared
                if (market.market_id, resolution.rules_hash) not in stored_versions
            ]
            if new_versions:
                await session.execute(insert(rule_versions), new_versions)

    @staticmethod
    def _invalidate_for_rule_change(
        market: DiscoveredMarket, spec: ResolutionSpec, rules_changed: bool
    ) -> tuple[DiscoveredMarket, ResolutionSpec]:
        if not rules_changed:
            return market, spec
        reasons = tuple(sorted({*market.no_trade_reasons, "rules_changed"}))
        ambiguities = tuple(sorted({*spec.ambiguities, "rules_changed"}))
        return (
            market.model_copy(
                update={"status": TradeStatus.NO_TRADE, "no_trade_reasons": reasons}
            ),
            spec.model_copy(
                update={"trade_allowed": False, "ambiguities": ambiguities}
            ),
        )


class PaperRepository:
    """Durable aggregate plus append-only evidence in the generic audit tables."""

    state_id = "paper-account-v1"

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def load(self) -> dict[str, object] | None:
        table = audit_metadata.tables["risk_snapshots"]
        async with self._sessions() as session:
            row = await session.execute(
                select(table.c.payload).where(table.c.id == self.state_id)
            )
            payload = row.scalar_one_or_none()
            return payload if isinstance(payload, dict) else None

    async def save(
        self,
        *,
        state: dict[str, object] | None,
        signals: list[dict[str, object]],
        orders: list[dict[str, object]],
        positions: list[dict[str, object]],
        fills: list[dict[str, object]],
    ) -> None:
        now = datetime.now(UTC)
        async with self._sessions.begin() as session:
            if state is not None:
                await self._upsert(
                    session,
                    "risk_snapshots",
                    [{"id": self.state_id, "recorded_at": now, "payload": state}],
                )
            for table_name, values in (
                ("signals", signals),
                ("orders", orders),
                ("positions", positions),
                ("fills", fills),
            ):
                await self._upsert(
                    session,
                    table_name,
                    [
                        {
                            "id": str(item["id"]),
                            "recorded_at": now,
                            "payload": item["payload"],
                        }
                        for item in values
                    ],
                )

    async def prune_signal_events(self, *, before: datetime) -> None:
        """Bound the actionable signal timeline while retaining latest-state rows."""

        table = audit_metadata.tables["signals"]
        async with self._sessions.begin() as session:
            await session.execute(
                delete(table).where(
                    table.c.id.like("paper-event-%"),
                    table.c.recorded_at < before,
                )
            )

    async def prune_paper_history(
        self,
        *,
        before: datetime,
        keep_order_ids: set[str] = frozenset(),
        keep_position_ids: set[str] = frozenset(),
        keep_fill_ids: set[str] = frozenset(),
    ) -> None:
        """Remove old paper audit rows while preserving live state and recent fills."""

        async with self._sessions.begin() as session:
            signals = audit_metadata.tables["signals"]
            await session.execute(
                delete(signals).where(
                    signals.c.recorded_at < before,
                    ~signals.c.id.like("paper-latest-%"),
                )
            )
            for table_name, keep_ids in (
                ("orders", keep_order_ids),
                ("positions", keep_position_ids),
                ("fills", keep_fill_ids),
            ):
                table = audit_metadata.tables[table_name]
                conditions = [table.c.recorded_at < before]
                if keep_ids:
                    conditions.append(~table.c.id.in_(tuple(keep_ids)))
                await session.execute(delete(table).where(*conditions))

    @staticmethod
    async def _upsert(
        session: AsyncSession, table_name: str, values: list[dict[str, object]]
    ) -> None:
        if not values:
            return
        table = audit_metadata.tables[table_name]
        statement = postgres_insert(table).values(values)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[table.c.id],
                set_={
                    "recorded_at": statement.excluded.recorded_at,
                    "payload": statement.excluded.payload,
                },
            )
        )
