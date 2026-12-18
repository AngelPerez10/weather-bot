"""Checkpoints, weather-cache snapshot and the audit queue."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter

from weather_trader.domain.models import Observation
from weather_trader.paper import PaperClosedTrade, PaperOrder, PaperPosition, PaperSignal
from weather_trader.runtime_parts.batches import _PaperPersistenceBatch
from weather_trader.runtime_parts.state import RuntimeState

logger = logging.getLogger("weather_trader.runtime")


class PersistenceLayer(RuntimeState):
    """Checkpoints, weather-cache snapshot and the audit queue."""

    async def _restore_weather_cache(self, now: datetime) -> None:
        """Reload the observation history snapshot written by the previous run.

        Rows are re-validated as `Observation` and subjected to the same 54h
        `observed_at` cutoff `_ingest_weather_observations` enforces, so a
        stale or hand-edited file can only ever contribute rows the live feeds
        would have kept anyway. `received_at` is preserved as recorded: a
        restored row is old news, and must never look like a fresh first-mover
        arrival to the engine.
        """

        if self._weather_cache_store is None:
            return
        try:
            payload = await self._weather_cache_store.load()
        except (OSError, TypeError, ValueError):
            logger.exception("Weather observation cache snapshot is invalid; ignoring it")
            return
        if not payload:
            return
        raw_rows = payload.get("observations")
        if not isinstance(raw_rows, list):
            logger.warning("Weather observation cache snapshot has no observation list")
            return
        cutoff = now - timedelta(hours=54)
        restored = 0
        for raw in raw_rows:
            try:
                observation = Observation.model_validate(raw)
            except (TypeError, ValueError):
                continue
            if observation.observed_at < cutoff:
                continue
            key = (observation.station_id.upper(), observation.observed_at)
            if key in self._weather_cache:
                continue
            self._weather_cache[key] = observation
            restored += 1
        if restored:
            self._weather_cache_revision = getattr(self, "_weather_cache_revision", 0) + 1
        self._weather_cache_restored_count = restored
        # Everything on disk is already in memory; the next save only happens
        # once a live feed changes something.
        self._weather_cache_saved_revision = self._weather_cache_revision
        logger.info(
            "Restored %d of %d cached observations from %s",
            restored,
            len(raw_rows),
            str(payload.get("checkpointed_at")),
        )

    async def _save_weather_cache(self, *, force: bool = False) -> None:
        if self._weather_cache_store is None:
            return
        revision = getattr(self, "_weather_cache_revision", 0)
        if not force and revision == self._weather_cache_saved_revision:
            return
        # Serialising a few thousand pydantic rows takes tens of milliseconds;
        # keep it off the trading loop.
        rows = list(self._weather_cache.values())

        def _dump() -> dict[str, object]:
            return {
                "checkpointed_at": datetime.now(UTC).isoformat(),
                "observations": [row.model_dump(mode="json") for row in rows],
            }

        try:
            payload = await asyncio.to_thread(_dump)
            await self._weather_cache_store.save(payload)
        except OSError:
            logger.exception("Weather observation cache snapshot write failed")
            return
        self._weather_cache_saved_revision = revision
        self._weather_cache_last_saved_at = datetime.now(UTC)

    async def _run_weather_cache_checkpoint(self) -> None:
        interval = float(self._settings.weather_cache_checkpoint_seconds)
        while True:
            await asyncio.sleep(interval)
            try:
                await self._save_weather_cache()
            except asyncio.CancelledError:
                raise
            except Exception:  # keep the snapshot task alive
                logger.exception("Weather observation cache snapshot failed")

    async def _restore_paper(self) -> None:
        try:
            payload = await self._paper_checkpoint.load()
        except (OSError, TypeError, ValueError):
            self._paper_restore_error = "invalid_local_checkpoint"
            logger.exception("Local paper checkpoint is invalid")
            return
        if payload is None:
            if self._paper_checkpoint.has_backup():
                self._paper_restore_error = "missing_local_checkpoint_with_backup"
                logger.error("Local paper checkpoint missing while a previous snapshot exists")
                return
            try:
                payload = await self._paper_repository.load()
            except Exception as exc:  # noqa: BLE001 - an unavailable ledger must block entries
                self._paper_persistence_error = type(exc).__name__
                self._paper_restore_error = "paper_database_restore_unavailable"
                logger.warning(
                    "Paper database restore unavailable: %s",
                    type(exc).__name__,
                )
        if payload is None:
            return
        try:
            raw_orders = payload.get("orders", [])
            raw_positions = payload.get("positions", [])
            raw_closed = payload.get("closed_trades", [])
            if (
                not isinstance(raw_orders, list)
                or not isinstance(raw_positions, list)
                or not isinstance(raw_closed, list)
            ):
                raise TypeError("Paper aggregate collections must be lists")
            cash = Decimal(str(payload["cash"]))
            previous = self._settings.paper_bankroll_top_up_from
            contribution = Decimal(0)
            if previous is not None:
                account = payload.get("account")
                if not isinstance(account, dict):
                    raise ValueError("Missing paper account for capital adjustment")
                starting = Decimal(str(account["starting_bankroll"]))
                target = self._settings.paper_bankroll
                if starting != target:
                    if starting != previous or target <= starting:
                        raise ValueError("Unexpected starting paper capital")
                    contribution = target - starting
            analytics = payload.get("analytics")
            self._paper.restore(
                cash=cash + contribution,
                realized_pnl=Decimal(str(payload["realized_pnl"])),
                metrics_realized_baseline=Decimal(
                    str(payload.get("metrics_realized_baseline", "0"))
                ),
                high_water_realized_profit=Decimal(str(payload["high_water_realized_profit"])),
                wins=int(str(payload["wins"])),
                losses=int(str(payload["losses"])),
                fills_today=int(str(payload.get("fills_today", 0))),
                sizing_level=int(str(payload.get("sizing_level", 0))),
                sizing_consecutive_wins=int(str(payload.get("sizing_consecutive_wins", 0))),
                orders=[PaperOrder.model_validate(item) for item in raw_orders],
                positions=[PaperPosition.model_validate(item) for item in raw_positions],
                closed_trades=[PaperClosedTrade.model_validate(item) for item in raw_closed],
                analytics=analytics if isinstance(analytics, dict) else None,
            )
            self._forecast.restore_usage(payload.get("forecast_usage"))
            if contribution:
                # Save the new basis before accepting entries, even on a quiet
                # day. Preserve the original orders, history and usage data.
                await self._save_local_paper_checkpoint({
                    **payload,
                    "cash": str(self._paper.cash),
                    "account": self._paper.account().model_dump(mode="json"),
                })
        except (ArithmeticError, KeyError, TypeError, ValueError):
            self._paper_restore_error = "invalid_paper_state"
            logger.exception("Stored paper state is invalid")

    def _paper_entry_block_reason(self) -> str | None:
        if self._paper_restore_error is not None:
            return "paper_restore_unhealthy"
        if self._paper_checkpoint_error is not None:
            return "paper_local_checkpoint_unhealthy"
        return "operator_paused" if self._paper_entries_paused else None

    def _paper_persistence_batch(
        self,
        new_signals: Sequence[PaperSignal],
        *,
        include_state: bool,
    ) -> _PaperPersistenceBatch | None:
        if not include_state and not new_signals:
            return None
        orders = list(self._paper.orders.values()) if include_state else []
        positions = list(self._paper.positions.values()) if include_state else []
        closed = self._paper.closed_trades if include_state else []
        state: dict[str, object] | None = None
        mirror_state_to_db = False
        if include_state:
            state = self._paper_checkpoint_payload(orders, positions, closed)
            mirror_state_to_db = self._state_db_backup_due()
        entry_fills: list[dict[str, object]] = [
            {
                "id": f"entry-{item.order_id}",
                "payload": {
                    "order_id": item.order_id,
                    "market_id": item.market_id,
                    "token_id": item.token_id,
                    "side": item.side,
                    "price": str(item.limit_price),
                    "filled_shares": str(item.original_shares - item.remaining_shares),
                    "paper": True,
                },
            }
            for item in orders
            if item.original_shares > item.remaining_shares
        ]
        exit_fills: list[dict[str, object]] = [
            {"id": item.trade_id, "payload": item.model_dump(mode="json")}
            for item in closed[-1000:]
        ]
        entry_fills = self._changed_audit_records("fills", entry_fills)
        exit_fills = self._changed_audit_records("fills", exit_fills)
        latest_signal_records: tuple[dict[str, object], ...] = tuple(
            {
                "id": f"paper-latest-{item.token_id}",
                "payload": item.model_dump(mode="json"),
            }
            for item in new_signals
        )
        actionable_floor = min(
            self._settings.paper_reference_entry_floor,
            self._settings.paper_ensemble_entry_floor,
            self._settings.paper_monotonic_entry_floor,
        )
        actionable_signal_events: tuple[dict[str, object], ...] = tuple(
            {
                "id": f"paper-event-{item.signal_id}",
                "payload": {
                    **item.model_dump(mode="json"),
                    "audit_kind": "actionable_transition",
                },
            }
            for item in new_signals
            if self._settings.paper_store_actionable_signal_events
            and (
                item.allowed
                or item.entry_block is not None
                or actionable_floor <= item.ask_price <= self._settings.paper_max_entry_price
            )
        )
        return _PaperPersistenceBatch(
            state=state,
            # Latest-state rows remain bounded. Only actionable price-band
            # transitions receive immutable IDs, and those are pruned after the
            # configured short retention window.
            signals=(*latest_signal_records, *actionable_signal_events),
            orders=tuple(
                self._changed_audit_records(
                    "orders",
                    [
                        {"id": item.order_id, "payload": item.model_dump(mode="json")}
                        for item in orders
                    ],
                )
            ),
            positions=tuple(
                {"id": item.position_id, "payload": item.model_dump(mode="json")}
                for item in positions
            ),
            fills=(*entry_fills, *exit_fills),
            mirror_state_to_db=mirror_state_to_db,
        )

    def _state_db_backup_due(self) -> bool:
        """Whether the 2.78MB aggregate blob is due for its database mirror."""

        interval = self._settings.paper_state_db_backup_seconds
        if interval <= 0:
            return True
        last = self._paper_state_db_backup_at
        if last is None:
            return True
        return (datetime.now(UTC) - last).total_seconds() >= interval

    def _changed_audit_records(
        self, table: str, records: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        """Drop records the audit database already holds unchanged.

        A terminal order never changes again, so re-sending it only refreshes
        its `recorded_at` and blocks the retention window from ever pruning it.
        """

        return [
            record
            for record in records
            if self._persisted_audit_fingerprints.get(f"{table}:{record['id']}")
            != self._audit_fingerprint(record["payload"])
        ]

    @staticmethod
    def _audit_fingerprint(payload: object) -> int:
        return hash(json.dumps(payload, sort_keys=True, default=str))

    def _remember_persisted_audit_records(self, batch: _PaperPersistenceBatch) -> None:
        """Record what a *successful* save wrote, so it is not written again."""

        if batch.state is not None and batch.mirror_state_to_db:
            self._paper_state_db_backup_at = datetime.now(UTC)
        for table, records in (
            ("orders", batch.orders),
            ("fills", batch.fills),
        ):
            for record in records:
                key = f"{table}:{record['id']}"
                self._persisted_audit_fingerprints[key] = self._audit_fingerprint(
                    record["payload"]
                )

    def _paper_checkpoint_payload(
        self,
        orders: Sequence[PaperOrder] | None = None,
        positions: Sequence[PaperPosition] | None = None,
        closed: Sequence[PaperClosedTrade] | None = None,
    ) -> dict[str, object]:
        orders = tuple(self._paper.orders.values()) if orders is None else tuple(orders)
        positions = tuple(self._paper.positions.values()) if positions is None else tuple(positions)
        closed = tuple(self._paper.closed_trades) if closed is None else tuple(closed)
        return {
            "cash": str(self._paper.cash),
            "realized_pnl": str(self._paper.realized_pnl),
            "metrics_realized_baseline": str(self._paper.metrics_realized_baseline),
            "high_water_realized_profit": str(self._paper.high_water_realized_profit),
            "wins": self._paper.wins,
            "losses": self._paper.losses,
            "fills_today": self._paper.fills_today,
            "sizing_level": self._paper.sizing_level,
            "sizing_consecutive_wins": self._paper.sizing_consecutive_wins,
            "account": self._paper.account().model_dump(mode="json"),
            "analytics": self._paper.analytics.snapshot(),
            "forecast_usage": self._forecast.usage_snapshot(),
            "orders": [item.model_dump(mode="json") for item in orders],
            "positions": [item.model_dump(mode="json") for item in positions],
            "closed_trades": [item.model_dump(mode="json") for item in closed[-1000:]],
        }

    async def _persist_forecast_usage_checkpoint(self) -> None:
        """Persist the usage guard even when no trade changes portfolio state."""

        async with self._paper_lock:
            payload = self._paper_checkpoint_payload()
        await self._save_local_paper_checkpoint(payload)

    async def _save_local_paper_checkpoint(self, payload: dict[str, object]) -> None:
        if self._paper_restore_error is not None:
            return
        async with self._paper_checkpoint_lock:
            now = datetime.now(UTC)
            try:
                await self._paper_checkpoint.save({**payload, "checkpointed_at": now.isoformat()})
            except OSError as exc:
                self._paper_checkpoint_error = type(exc).__name__
                self._paper_local_checkpoint_retry_at = now + timedelta(seconds=5)
                logger.exception("Local paper checkpoint write failed")
            else:
                if self._paper_checkpoint_error is not None:
                    self._paper_force_full_entry_sweep = True
                self._paper_last_local_checkpoint_at = datetime.now(UTC)
                self._paper_checkpoint_error = None
                self._paper_local_checkpoint_retry_at = None

    async def _enqueue_persistence(self, batch: _PaperPersistenceBatch) -> None:
        # The portfolio aggregate is tiny and is the only state needed for a
        # safe restart. Persist it locally before treating PostgreSQL as a
        # best-effort audit destination.
        if batch.state is not None:
            await self._save_local_paper_checkpoint(batch.state)
        while self._paper_persistence_queue.full():
            try:
                self._paper_persistence_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._paper_persistence_queue.task_done()
            self._paper_persistence_dropped_batches += 1
        self._paper_persistence_queue.put_nowait(batch)

    async def _run_paper_persistence(self) -> None:
        while True:
            batches = [await self._paper_persistence_queue.get()]
            if self._settings.paper_persistence_coalesce_ms > 0:
                await asyncio.sleep(self._settings.paper_persistence_coalesce_ms / 1000)
            # Drain everything waiting, not an arbitrary slice of it. The merge
            # below keys records by id, so a longer drain collapses repeated
            # updates of the same signal or position into one row instead of
            # writing them across several round trips -- and a round trip to
            # the hosted audit database costs ~1.5s, long enough that a 32-batch
            # cap left the rest of a burst queued until the queue overflowed
            # and _enqueue_persistence dropped the oldest batches outright.
            # The queue is bounded, so this drain is bounded with it.
            while len(batches) < self._settings.paper_persistence_queue_max_batches:
                try:
                    batches.append(self._paper_persistence_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            batch = self._merge_persistence_batches(batches)
            journal = getattr(self, "_paper_journal", None)
            if journal is not None:
                try:
                    await journal.append(
                        batch.signals, batch.fills,
                        f"{self._code_revision}/{self._paper_profile_revision}",
                    )
                except (OSError, sqlite3.Error) as exc:
                    self._paper_journal_error = type(exc).__name__
                    logger.warning("Paper decision journal unavailable: %s", self._paper_journal_error)
                else:
                    self._paper_journal_error = None
            retry_delay = 0.25
            consecutive_failures = 0
            while True:
                started = perf_counter()
                try:
                    await self._paper_repository.save(
                        # Local checkpoint already took `state` unconditionally
                        # in _enqueue_persistence; only the database mirror is
                        # throttled.
                        state=batch.state if batch.mirror_state_to_db else None,
                        signals=list(batch.signals),
                        orders=list(batch.orders),
                        positions=list(batch.positions),
                        fills=list(batch.fills),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - preserve the batch on any driver failure
                    self._paper_persistence_error = type(exc).__name__
                    consecutive_failures += 1
                    logger.warning(
                        "Paper persistence unavailable; retrying in %.2fs: %s: %s",
                        retry_delay,
                        type(exc).__name__,
                        str(exc)[:400],
                    )
                    # pool_pre_ping only discards a connection whose disconnect
                    # exception its dialect recognizes as one; a Render-side
                    # reset that surfaces as InvalidAuthorizationSpecification
                    # Error is not on that list, so a poisoned pool keeps
                    # handing back the same broken connections forever
                    # otherwise -- this is what a manual service restart was
                    # fixing every time, done automatically instead.
                    if consecutive_failures % 3 == 0:
                        try:
                            await self._database.reset_pool()
                        except Exception:  # noqa: BLE001 - a failed pool reset cannot discard a batch
                            logger.warning(
                                "Connection pool reset failed; will keep retrying"
                            )
                    await asyncio.sleep(retry_delay)
                    # 2026-09-06: measured directly against the live DB (a
                    # fresh, unpooled asyncpg.connect(), no app code involved)
                    # -- Render's InvalidAuthorizationSpecificationError is a
                    # RANDOM per-attempt rejection, not a sustained outage or a
                    # poisoned pool: 3 of 4 back-to-back fresh connections
                    # failed this way and the 4th succeeded immediately. A 60s
                    # backoff cap was built for a real outage that needs
                    # waiting out; it only makes a problem that resolves
                    # within a handful of quick retries take far longer than
                    # it has to. Capped low instead so a bad streak keeps
                    # retrying every few seconds rather than settling into a
                    # 60s wait for what usually clears on the next attempt.
                    retry_delay = min(retry_delay * 2, 3.0)
                    continue
                self._paper_persistence_error = None
                self._remember_persisted_audit_records(batch)
                persisted_at = datetime.now(UTC)
                self._paper_last_persisted_at = persisted_at
                self._paper_last_persistence_ms = (perf_counter() - started) * 1000
                self._paper_last_persisted_signals = len(batch.signals)
                last_pruned_at = getattr(self, "_paper_signal_events_pruned_at", None)
                prune_due = last_pruned_at is None or persisted_at - last_pruned_at >= timedelta(
                    hours=1
                )
                prune = getattr(self._paper_repository, "prune_paper_history", None)
                if prune_due and prune is not None:
                    try:
                        await prune(
                            before=persisted_at
                            - timedelta(hours=self._settings.paper_audit_retention_hours),
                            keep_order_ids={
                                item.order_id
                                for item in self._paper.orders.values()
                                if item.status in {"OPEN", "PARTIAL"}
                            },
                            keep_position_ids={
                                item.position_id for item in self._paper.positions.values()
                            },
                            keep_fill_ids={
                                item.trade_id for item in self._paper.closed_trades[-1000:]
                            },
                        )
                    except Exception as exc:  # noqa: BLE001 - retention cannot interrupt persistence
                        logger.warning(
                            "Paper signal event pruning unavailable: %s",
                            type(exc).__name__,
                        )
                    else:
                        self._paper_signal_events_pruned_at = persisted_at
                elif prune_due:
                    # Compatibility with lightweight repository doubles and old
                    # deployments during a rolling upgrade.
                    prune_events = getattr(self._paper_repository, "prune_signal_events", None)
                    if prune_events is not None:
                        try:
                            await prune_events(
                                before=persisted_at
                                - timedelta(hours=self._settings.paper_audit_retention_hours)
                            )
                        except Exception as exc:  # noqa: BLE001 - retain audit data on driver failure
                            logger.warning(
                                "Paper signal event pruning unavailable: %s",
                                type(exc).__name__,
                            )
                        else:
                            self._paper_signal_events_pruned_at = persisted_at
                for _ in batches:
                    self._paper_persistence_queue.task_done()
                break

    @staticmethod
    def _merge_persistence_batches(
        batches: Sequence[_PaperPersistenceBatch],
    ) -> _PaperPersistenceBatch:
        state = next(
            (batch.state for batch in reversed(batches) if batch.state is not None),
            None,
        )

        def merged_records(attribute: str) -> tuple[dict[str, object], ...]:
            records: dict[str, dict[str, object]] = {}
            for batch in batches:
                values = getattr(batch, attribute)
                if not isinstance(values, tuple):
                    raise TypeError("Paper persistence batch records must be tuples")
                for value in values:
                    records[str(value["id"])] = value
            return tuple(records.values())

        return _PaperPersistenceBatch(
            state=state,
            signals=merged_records("signals"),
            orders=merged_records("orders"),
            positions=merged_records("positions"),
            fills=merged_records("fills"),
            # If any batch in the drain was due for the database mirror, the
            # merged one is too -- the merge keeps only the newest state, so
            # dropping the flag here would skip that mirror entirely.
            mirror_state_to_db=any(batch.mirror_state_to_db for batch in batches),
        )

    def _sync_paper_read_model(self, *, throttled: bool = False) -> None:
        if throttled:
            now = perf_counter()
            last = self._read_model_synced_at
            if last is not None and now - last < self._READ_MODEL_MIN_INTERVAL_SECONDS:
                return
            self._read_model_synced_at = now
        else:
            self._read_model_synced_at = perf_counter()
        self._read_model.paper_account = self._paper.account()
        self._read_model.paper_orders = sorted(
            self._paper.orders.values(),
            key=lambda item: item.submitted_at,
            reverse=True,
        )
        self._read_model.paper_positions = sorted(
            self._paper.positions.values(),
            key=lambda item: item.opened_at,
            reverse=True,
        )
        self._read_model.paper_trades = sorted(
            self._paper.closed_trades, key=lambda item: item.closed_at, reverse=True
        )
        latest_signals: dict[str, PaperSignal] = {}
        for signal in self._paper.signals:
            latest_signals[signal.token_id] = signal
        self._read_model.paper_signals = sorted(
            latest_signals.values(),
            key=lambda item: item.generated_at,
            reverse=True,
        )
