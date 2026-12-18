from __future__ import annotations

import ssl
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from urllib.parse import urlsplit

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


_LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}


def _asyncpg_connect_args(async_url: str) -> dict[str, object]:
    """SSL settings asyncpg needs to reach a managed Postgres that mandates TLS.

    Unlike libpq (psycopg2), asyncpg does **not** negotiate SSL by default and
    ignores an `sslmode=` query parameter. When the audit mirror lived on Render
    it flipped to *require* TLS on 2026-09-10 and every connection began failing
    with `InvalidAuthorizationSpecificationError: SSL/TLS required` until this
    was added. We encrypt but do not verify the chain: a managed provider fronts
    the database with an internal hostname and rotates the leaf cert, so
    `verify-full` would break on the next rotation for no real gain on a
    connection already inside the provider network.

    A local database (Unix socket, or TCP to localhost -- the audit mirror moved
    onto the VPS on 2026-09-10) never speaks TLS: asyncpg raises if handed an
    SSL context for a Unix socket, and there is nothing to encrypt on loopback.
    So SSL is attached only for a TCP connection to a remote host.
    """

    if not async_url.startswith("postgresql+asyncpg://"):
        return {}
    host = urlsplit(async_url).hostname or ""
    if host.lower() in _LOCAL_HOSTS:
        return {}
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return {"ssl": context}


class Database:
    """Owns the async SQLAlchemy 2 engine used by the control-plane repositories."""

    def __init__(self, url: str) -> None:
        async_url = normalize_async_database_url(url)
        engine_kwargs: dict[str, object] = {
            "connect_args": _asyncpg_connect_args(async_url),
            # pool_pre_ping validates a connection on checkout and transparently
            # replaces a dead one for one cheap round trip -- against a local
            # socket that round trip is sub-millisecond, so it stays on.
            "pool_pre_ping": True,
        }
        if async_url.startswith("postgresql"):
            # Age connections out by wall clock (not idleness); the persistence
            # worker drains its queue continuously so idle-timeout recycling
            # never fired anyway.
            engine_kwargs["pool_recycle"] = 1800
            # Bound the pool explicitly. The default (5 + 10 overflow) let a
            # retry storm during a database restart open 15 connections from
            # this one engine -- most of a small managed instance's
            # max_connections budget -- which turned a brief provider blip into
            # a connection-exhaustion outage that outlasted the blip
            # (2026-09-10 incident). The persistence worker is single-flight and
            # discovery writes in one short transaction, so a tiny pool is
            # plenty and caps our blast radius on the shared server. (Skipped
            # for the SQLite engine the tests use -- its pool rejects these.)
            engine_kwargs["pool_size"] = 3
            engine_kwargs["max_overflow"] = 2
            engine_kwargs["pool_timeout"] = 30
        self.engine: AsyncEngine = create_async_engine(async_url, **engine_kwargs)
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


class DisabledDiscoveryRepository:
    """Stand-in when the audit mirror is switched off: accepts and drops rows."""

    async def upsert(
        self, rows: Sequence[tuple[DiscoveredMarket, ResolutionSpec]]
    ) -> None:
        return None


class DisabledPaperRepository:
    """Stand-in when the audit mirror is switched off.

    `load` returns nothing (the local checkpoint is the only restore source) and
    `save` drops the batch. No prune methods: the runtime skips pruning when a
    repository does not offer them.
    """

    async def load(self) -> dict[str, object] | None:
        return None

    async def save(
        self,
        *,
        state: dict[str, object] | None,
        signals: list[dict[str, object]],
        orders: list[dict[str, object]],
        positions: list[dict[str, object]],
        fills: list[dict[str, object]],
    ) -> None:
        return None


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
        keep_order_ids: AbstractSet[str] = frozenset(),
        keep_position_ids: AbstractSet[str] = frozenset(),
        keep_fill_ids: AbstractSet[str] = frozenset(),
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

    # Each upsert row binds 3 parameters (id, recorded_at, payload) and
    # PostgreSQL's wire protocol caps a single statement at 32767 bound
    # parameters. A normal coalesced batch is tiny, but a backlog that built up
    # while the database was unreachable is merged into one flush -- on
    # 2026-09-10 the first flush after a 15h outage carried well over 10k rows
    # in one table and every retry died with "the number of query arguments
    # cannot exceed 32767", wedging the worker permanently. Chunk below the
    # limit with headroom.
    _UPSERT_CHUNK_ROWS = 5000

    @classmethod
    async def _upsert(
        cls, session: AsyncSession, table_name: str, values: list[dict[str, object]]
    ) -> None:
        if not values:
            return
        table = audit_metadata.tables[table_name]
        for start in range(0, len(values), cls._UPSERT_CHUNK_ROWS):
            chunk = values[start : start + cls._UPSERT_CHUNK_ROWS]
            statement = postgres_insert(table).values(chunk)
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[table.c.id],
                    set_={
                        "recorded_at": statement.excluded.recorded_at,
                        "payload": statement.excluded.payload,
                    },
                )
            )
