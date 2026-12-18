"""Dry-run mirroring of paper orders and execution readiness."""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal

from weather_trader.config import ExecutionMode
from weather_trader.execution import DryRunOrderIntent, OrderSide, TimeInForce
from weather_trader.paper import PaperClosedTrade, PaperOrder
from weather_trader.runtime_parts.market_stream import MarketStreamLayer

logger = logging.getLogger("weather_trader.runtime")


class ShadowExecutionLayer(MarketStreamLayer):
    """Dry-run mirroring of paper orders and execution readiness."""

    def _mirror_dry_run_entry(
        self, order: PaperOrder, filled_shares: Decimal, event_id: str
    ) -> None:
        book = self._book_cache.get(order.token_id)
        immediate = bool(
            order.aggressive_after is not None and order.aggressive_after <= order.submitted_at
        )
        time_in_force = TimeInForce.FOK if immediate else TimeInForce.GTC
        available_depth = (
            book.ask_depth_between(order.minimum_entry_price, order.max_entry_price)
            if book is not None
            else Decimal(0)
        )
        result = self._dry_run_execution.submit(
            DryRunOrderIntent(
                client_order_id=event_id,
                market_id=order.market_id,
                token_id=order.token_id,
                side=OrderSide.BUY,
                time_in_force=time_in_force,
                price=order.limit_price,
                shares=filled_shares,
                created_at=order.submitted_at,
                book_received_at=self._book_received_at(book),
                available_depth=available_depth,
                expires_at=None,
            ),
            market_stream_connected=self._market_stream_connected(),
        )
        if not result.accepted:
            logger.info(
                "Dry-run live entry rejected client_order_id=%s reasons=%s",
                event_id,
                ",".join(result.reasons),
            )

    def _mirror_dry_run_exit(self, trade: PaperClosedTrade) -> None:
        token_id = trade.token_id or next(
            (
                order.token_id
                for order in self._paper.orders.values()
                if order.market_id == trade.market_id
            ),
            "",
        )
        book = self._book_cache.get(token_id)
        if book is None:
            entry_order = next(
                (
                    order
                    for order in self._paper.orders.values()
                    if order.market_id == trade.market_id and order.purpose == "ENTRY"
                ),
                None,
            )
            book = self._book_cache.get(entry_order.token_id) if entry_order is not None else None
        available_depth = (
            book.bid_depth_at_or_above(trade.exit_price) if book is not None else Decimal(0)
        )
        result = self._dry_run_execution.submit(
            DryRunOrderIntent(
                client_order_id=f"exit-{trade.trade_id}",
                market_id=trade.market_id,
                token_id=token_id,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.FOK,
                price=trade.exit_price,
                shares=trade.shares,
                created_at=trade.closed_at,
                book_received_at=self._book_received_at(book),
                available_depth=available_depth,
                full_exit=True,
            ),
            market_stream_connected=self._market_stream_connected(),
        )
        if not result.accepted:
            logger.info(
                "Dry-run live exit rejected trade_id=%s reasons=%s",
                trade.trade_id,
                ",".join(result.reasons),
            )

    def execution_readiness(self) -> dict[str, object]:
        """Expose live-shaped dry-run evidence while real submission stays absent."""

        shadow_live_blockers: list[str] = []
        if not self._settings.paper_shadow_live_enabled:
            shadow_live_blockers.append("shadow_live_disabled")
        if not self._market_stream_connected():
            shadow_live_blockers.append("market_stream_disconnected")
        if self._paper_cycle_is_stale():
            shadow_live_blockers.append("paper_cycle_stale")
        if self._paper_weather_refresh_error:
            shadow_live_blockers.append("weather_provider_unhealthy")
        if (
            self._settings.paper_forecast_ensemble_enabled
            and self._paper_forecast_refresh_error
        ):
            shadow_live_blockers.append("forecast_provider_unhealthy")
        if self._paper_restore_error is not None or self._paper_checkpoint_error is not None:
            shadow_live_blockers.append("paper_local_checkpoint_unhealthy")
        if self._paper_resolution_error:
            shadow_live_blockers.append("resolution_provider_unhealthy")
        # The adapter is implemented and can be tested independently, but the
        # paper engine remains the selected execution loop until an explicit
        # live canary integration/review is completed.
        real_blockers = ["live_router_not_wired_to_trading_loop"]
        real_blockers.extend(self._live_execution.blockers())
        real_blockers.extend(["authenticated_user_stream_not_configured", "geoblock_not_verified"])
        real_blockers.extend(shadow_live_blockers)
        snapshot = asdict(self._dry_run_execution.snapshot())
        return {
            "mode": ("shadow_live" if self._settings.paper_shadow_live_enabled else "paper"),
            "code_revision": self._code_revision,
            "paper_profile_revision": self._paper_profile_revision,
            "paper_profile": self._paper_profile,
            "ready_for_shadow_live": not shadow_live_blockers,
            "ready_for_live": False,
            "execution_remains_disabled": True,
            "shadow_live_blockers": sorted(set(shadow_live_blockers)),
            "live_blockers": sorted(set(real_blockers)),
            "warnings": (["paper_persistence_unhealthy"] if self._paper_persistence_error else []),
            "order_policy": {
                "entry_time_in_force": ["GTC", "FOK"],
                "exit_time_in_force": "FOK",
                "full_exit_required": True,
                "final_exit_price": str(self._settings.paper_exit_final),
                "max_book_age_seconds": min(
                    self._settings.paper_entry_book_max_age_seconds,
                    self._settings.paper_exit_book_max_age_seconds,
                ),
                "max_order_notional": str(self._settings.paper_max_order_notional),
                "cancel_on_disconnect": True,
            },
            "performance": {
                "decision_cycle_ms": self._paper_last_cycle_ms,
                "market_reaction_latency_ms": self._paper_last_reaction_latency_ms,
                "market_stream_connected": self._market_stream_connected(),
                "market_stream_connections": len(self._market_streams),
                "market_stream_tokens": len(self._market_stream_tokens),
                "persistence_queue_depth": self._paper_persistence_queue.qsize(),
                "persistence_queue_capacity": (self._settings.paper_persistence_queue_max_batches),
                "persistence_dropped_batches": (self._paper_persistence_dropped_batches),
            },
            "dry_run_router": snapshot,
            "live_router": self._live_execution.snapshot(),
        }

    def _paper_cycle_is_stale(self, now: datetime | None = None) -> bool:
        if self._settings.execution_mode is not ExecutionMode.PAPER:
            return False
        if self._paper.last_cycle_at is None:
            return True
        checked_at = now or datetime.now(UTC)
        maximum_age = max(10.0, self._settings.paper_cycle_seconds * 5)
        return (checked_at - self._paper.last_cycle_at).total_seconds() > maximum_age
