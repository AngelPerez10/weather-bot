"""Matched, direct-ask experiments. No trading adapter or main account is used."""

from __future__ import annotations

import asyncio
import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Literal

from weather_trader.analysis.confirmation_store import ConfirmationStore, Trial
from weather_trader.analysis.race_log import Crossing
from weather_trader.config import Settings
from weather_trader.discovery.gamma import MarketResolution
from weather_trader.market_data.fees import taker_fee_per_share, weather_taker_rate_at
from weather_trader.paper import PaperCandidate, PaperTradingEngine

DELAYS: tuple[Literal[0, 2, 5, 20], ...] = (0, 2, 5, 20)
NOTIONAL = Decimal(10)
_MAX_SLIP = timedelta(seconds=1)
type Key = tuple[str, int]


class ConfirmationStudy:
    """Each trial gets its own empty simulation and the exact same entry filters.

    Delay is applied by the clock here, never by sleeping in the main engine.
    An unobserved price, a late sample or a restarted timer is a miss. Only
    immediately marketable orders qualify, with no inferred passive fills.
    """

    def __init__(self, settings: Settings, path: Path) -> None:
        self.store = ConfirmationStore(path)
        self.settings = settings.model_copy(
            update={
                "paper_first_mover_primary_confirmation_seconds": 0.0,
                "paper_require_contractual_seal": True,
                "paper_probabilistic_entry_enabled": False,
                "paper_first_mover_secondary_enabled": False,
                # Preserve the independent $10 comparison across changes
                # to portfolio allocation in the main paper account.
                "paper_daily_risk_slots": 1,
                "paper_min_order_notional": NOTIONAL,
            }
        )
        self.rows: dict[Key, Trial] = {}
        self.pending: dict[Key, Trial] = {}
        self._engines: dict[Key, PaperTradingEngine] = {}
        self._dirty: set[Key] = set()
        self.wakeup = asyncio.Event()
        self.ready = False
        self.error: str | None = None
        self.resolution_error: str | None = None

    async def restore(self, now: datetime) -> None:
        try:
            rows = await asyncio.to_thread(self.store.load, now)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            self.error = type(exc).__name__
            return
        for trial in rows:
            self.rows[trial.key] = trial
            if trial.state in {"waiting", "submitted"}:
                self._miss(trial, "restart")
        self.ready = True

    async def flush(self) -> None:
        if not self.ready or not self._dirty:
            return
        keys, self._dirty = self._dirty, set()
        snapshots = [self.rows[key].model_copy() for key in keys]
        try:
            await asyncio.to_thread(self.store.save, snapshots)
        except asyncio.CancelledError:
            self._dirty.update(keys)
            raise
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            self.error = type(exc).__name__
            self._dirty.update(keys)
        else:
            self.error = None

    def prune_memory(self, now: datetime) -> None:
        cutoff = now - timedelta(days=30)
        for key, trial in list(self.rows.items()):
            if (
                trial.started < cutoff
                and key not in self._dirty
                and trial.state in {"settled", "missed"}
            ):
                del self.rows[key]

    def start(self, crossing: Crossing, rule_hash: str, first: PaperCandidate | None) -> None:
        if not self.ready or (crossing.market.market_id, 0) in self.rows:
            return
        for seconds in DELAYS:
            trial = Trial(
                market_id=crossing.market.market_id,
                token_id=crossing.token,
                side=crossing.side,
                station=crossing.market.station_id,
                rule_hash=rule_hash,
                started=crossing.sampled_at,
                observed=crossing.observed_at,
                received=crossing.received_at,
                seconds=seconds,
                due=crossing.sampled_at + timedelta(seconds=seconds),
                latency_ms=self.settings.paper_taker_simulation_latency_ms,
            )
            self.rows[trial.key] = self.pending[trial.key] = trial
            self._dirty.add(trial.key)
            if not seconds:
                self._step(trial, crossing.sampled_at, first)
        self.wakeup.set()

    def _miss(self, trial: Trial, reason: str) -> None:
        trial.state, trial.reason = "missed", reason
        self._dirty.add(trial.key)
        self._engines.pop(trial.key, None)
        self.pending.pop(trial.key, None)

    def next_timeout(self, now: datetime) -> float | None:
        if not self.pending:
            return None
        return max(0.025, (min(t.due for t in self.pending.values()) - now).total_seconds())

    def advance(
        self, now: datetime, candidate_for: Callable[[Trial], PaperCandidate | None]
    ) -> None:
        for trial in list(self.pending.values()):
            if now < trial.due:
                continue
            if now - trial.due > _MAX_SLIP:
                self._miss(trial, "late_sample")
                continue
            try:
                self._step(trial, now, candidate_for(trial))
            except Exception as exc:  # noqa: BLE001 - one failed trial cannot stop other timers
                self._miss(trial, "evaluation_error")
                self.error = type(exc).__name__

    def _step(self, trial: Trial, now: datetime, candidate: PaperCandidate | None) -> None:
        self._dirty.add(trial.key)
        if candidate is None:
            self._miss(trial, "missing_book_or_evidence")
            return
        book = candidate.book
        if (
            candidate.market.market_id != trial.market_id
            or candidate.spec.rules_hash != trial.rule_hash
            or candidate.token_id != trial.token_id
            or book.token_id != trial.token_id
            or candidate.outcome != trial.side
            or candidate.spec.station_id != trial.station
        ):
            self._miss(trial, "contract_changed")
            return
        stamp = book.validated_at_ms or book.received_at_ms
        age_ms = int(now.timestamp() * 1000) - stamp if stamp is not None else -1
        if (
            not book.synchronized
            or stamp is None
            or not 0 <= age_ms <= self.settings.paper_entry_book_max_age_seconds * 1000
        ):
            self._miss(trial, "stale_book")
            return
        if trial.state == "waiting":
            trial.quoted, trial.ask = now, book.best_ask
            trial.depth = book.ask_depth_at_or_below(self.settings.paper_max_entry_price)
            self._submit(trial, now, candidate)
        elif trial.state == "submitted":
            if stamp < int(trial.due.timestamp() * 1000):
                # A post-latency heartbeat or a new quote must confirm depth.
                # Try again within the sampling window, never backdate it.
                trial.reason = "execution_unconfirmed"
                return
            trial.reason = None
            self._execute(trial, now, candidate)

    def _submit(self, trial: Trial, now: datetime, candidate: PaperCandidate) -> None:
        ask = trial.ask
        if ask is None:
            self._miss(trial, "no_ask")
            return
        if ask <= 0 or ask > self.settings.paper_max_entry_price:
            self._miss(trial, "price_outside_limit")
            return
        if trial.depth < candidate.min_order_size:
            self._miss(trial, "below_lot")
            return
        engine = PaperTradingEngine(self.settings)
        signal = engine._signal(candidate, now)
        if not signal.allowed or signal.probabilistic_entry:
            self._miss(trial, signal.reasons[0] if signal.reasons else "blocked_by_policy")
            return
        order = engine._entry_order(candidate, signal, now)
        # A passive bid with zero wait can cross after the same network
        # latency. It receives no passive trades in this experiment.
        executable_at = now + timedelta(milliseconds=trial.latency_ms)
        if (
            order is None
            or order.aggressive_after != executable_at
            or not order.minimum_entry_price <= ask <= order.max_entry_price
        ):
            self._miss(trial, "no_immediate_order")
            return
        rate = order.taker_fee_rate
        if rate is None:
            rate = weather_taker_rate_at(now)
        all_in = ask + taker_fee_per_share(ask, rate)
        cap = (NOTIONAL / all_in).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
        requested = min(order.original_shares, cap)
        if requested < candidate.min_order_size:
            self._miss(trial, "below_lot")
            return
        engine.orders[order.order_id] = order.model_copy(
            update={
                "original_shares": requested,
                "remaining_shares": requested,
                "max_entry_price": ask,
            }
        )
        self._engines[trial.key] = engine
        trial.state, trial.requested = "submitted", requested
        trial.due = executable_at

    def _execute(self, trial: Trial, now: datetime, candidate: PaperCandidate) -> None:
        engine = self._engines.pop(trial.key)
        engine._process_orders(
            {trial.token_id: candidate.book},
            now,
            [],
            candidates_by_token={trial.token_id: candidate},
        )
        position = engine.positions.get(trial.market_id)
        if position is None:
            order = next(iter(engine.orders.values()))
            self._miss(trial, order.cancel_reason or "no_executable_depth")
            return
        trial.state, trial.executed = "filled", now
        trial.shares, trial.cost, trial.fees = (
            position.shares,
            position.cost_basis,
            position.entry_fees,
        )
        self.pending.pop(trial.key, None)

    def unresolved(self) -> set[str]:
        return {t.market_id for t in self.rows.values() if t.state == "filled"}

    def settle(self, result: MarketResolution) -> None:
        prices = result.outcome_prices
        if (
            not result.closed
            or not result.resolved
            or set(prices) != {"yes", "no"}
            or set(prices.values()) != {Decimal(0), Decimal(1)}
        ):
            return
        for seconds in DELAYS:
            trial = self.rows.get((result.market_id, seconds))
            if not trial or trial.state != "filled" or not trial.executed:
                continue
            if result.fetched_at < trial.executed:
                continue
            trial.pnl = trial.shares * prices[trial.side.casefold()] - trial.cost
            trial.state, trial.settled = "settled", result.fetched_at
            self._dirty.add(trial.key)

    def summary(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for seconds in DELAYS:
            rows = [t for t in self.rows.values() if t.seconds == seconds]
            closed = [t for t in rows if t.state == "settled" and t.pnl is not None]
            reasons = Counter(t.reason for t in rows if t.reason)
            result.append(
                {
                    "seconds": seconds,
                    "samples": len(rows),
                    "quoted": sum(t.ask is not None for t in rows),
                    "filled": sum(t.state in {"filled", "settled"} for t in rows),
                    "pending": sum(t.state == "filled" for t in rows),
                    "wins": sum(t.pnl is not None and t.pnl > 0 for t in closed),
                    "losses": sum(t.pnl is not None and t.pnl < 0 for t in closed),
                    "net": str(sum((t.pnl or Decimal(0) for t in closed), Decimal(0)))
                    if closed
                    else None,
                    "missed": dict(reasons.most_common()),
                }
            )
        return result
