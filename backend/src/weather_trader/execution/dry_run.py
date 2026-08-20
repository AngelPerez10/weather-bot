from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from time import perf_counter


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class TimeInForce(StrEnum):
    GTC = "GTC"
    GTD = "GTD"
    FOK = "FOK"


@dataclass(frozen=True)
class DryRunExecutionPolicy:
    """Fail-closed policy shared by shadow validation and future live routing."""

    max_book_age_seconds: float = 2.0
    max_order_notional: Decimal = Decimal(20)
    final_exit_price: Decimal = Decimal("0.99")
    require_full_exit_fok: bool = True


@dataclass(frozen=True)
class DryRunOrderIntent:
    client_order_id: str
    market_id: str
    token_id: str
    side: OrderSide
    time_in_force: TimeInForce
    price: Decimal
    shares: Decimal
    created_at: datetime
    book_received_at: datetime | None
    available_depth: Decimal
    expires_at: datetime | None = None
    full_exit: bool = False
    tick_size: Decimal = Decimal("0.01")
    neg_risk: bool = False
    post_only: bool = False

    @property
    def notional(self) -> Decimal:
        return self.price * self.shares

    def fingerprint(self) -> tuple[object, ...]:
        return (
            self.market_id,
            self.token_id,
            self.side,
            self.time_in_force,
            self.price,
            self.shares,
            self.expires_at,
            self.full_exit,
            self.tick_size,
            self.neg_risk,
            self.post_only,
        )


@dataclass(frozen=True)
class DryRunOrderResult:
    client_order_id: str
    accepted: bool
    reasons: tuple[str, ...]
    validated_at: datetime
    validation_ms: float
    idempotent_replay: bool = False
    network_submission_enabled: bool = False


@dataclass(frozen=True)
class DryRunExecutionSnapshot:
    mode: str
    network_submission_enabled: bool
    submissions_total: int
    unique_intents: int
    accepted_total: int
    rejected_total: int
    accepted_entry_intents: int
    accepted_exit_intents: int
    rejected_entry_intents: int
    rejected_exit_intents: int
    idempotent_replays: int
    idempotency_conflicts: int
    last_validation_ms: float | None
    average_validation_ms: float | None
    last_validated_at: datetime | None


class DryRunExecutionRouter:
    """Validate live-shaped orders without a signer or network submission path."""

    network_submission_enabled = False

    def __init__(self, policy: DryRunExecutionPolicy | None = None) -> None:
        self.policy = policy or DryRunExecutionPolicy()
        self._results: dict[str, tuple[tuple[object, ...], DryRunOrderResult]] = {}
        self._submissions_total = 0
        self._accepted_total = 0
        self._rejected_total = 0
        self._idempotent_replays = 0
        self._idempotency_conflicts = 0
        self._validation_ms_total = 0.0
        self._last_result: DryRunOrderResult | None = None

    def submit(
        self,
        intent: DryRunOrderIntent,
        *,
        now: datetime | None = None,
        market_stream_connected: bool,
        kill_switch_engaged: bool = False,
    ) -> DryRunOrderResult:
        """Validate and record an intent; this method can never transmit an order."""

        started = perf_counter()
        validated_at = now or datetime.now(UTC)
        self._submissions_total += 1
        fingerprint = intent.fingerprint()
        stored = self._results.get(intent.client_order_id)
        if stored is not None:
            stored_fingerprint, stored_result = stored
            if stored_fingerprint == fingerprint:
                self._idempotent_replays += 1
                replay = replace(
                    stored_result,
                    idempotent_replay=True,
                    validated_at=validated_at,
                    validation_ms=(perf_counter() - started) * 1000,
                )
                self._record_latency(replay)
                return replay
            self._idempotency_conflicts += 1
            return self._result(
                intent.client_order_id,
                ("client_order_id_conflict",),
                validated_at,
                started,
                store=False,
            )

        reasons = self._validate(
            intent,
            validated_at,
            market_stream_connected=market_stream_connected,
            kill_switch_engaged=kill_switch_engaged,
        )
        result = self._result(
            intent.client_order_id,
            reasons,
            validated_at,
            started,
            store=False,
        )
        self._results[intent.client_order_id] = (fingerprint, result)
        return result

    def snapshot(self) -> DryRunExecutionSnapshot:
        validations = self._accepted_total + self._rejected_total
        unique_results = [
            (fingerprint, result)
            for fingerprint, result in self._results.values()
        ]
        accepted_entry_intents = sum(
            result.accepted and fingerprint[2] is OrderSide.BUY
            for fingerprint, result in unique_results
        )
        accepted_exit_intents = sum(
            result.accepted and fingerprint[2] is OrderSide.SELL
            for fingerprint, result in unique_results
        )
        rejected_entry_intents = sum(
            not result.accepted and fingerprint[2] is OrderSide.BUY
            for fingerprint, result in unique_results
        )
        rejected_exit_intents = sum(
            not result.accepted and fingerprint[2] is OrderSide.SELL
            for fingerprint, result in unique_results
        )
        return DryRunExecutionSnapshot(
            mode="dry_run",
            network_submission_enabled=False,
            submissions_total=self._submissions_total,
            unique_intents=len(self._results),
            accepted_total=self._accepted_total,
            rejected_total=self._rejected_total,
            accepted_entry_intents=accepted_entry_intents,
            accepted_exit_intents=accepted_exit_intents,
            rejected_entry_intents=rejected_entry_intents,
            rejected_exit_intents=rejected_exit_intents,
            idempotent_replays=self._idempotent_replays,
            idempotency_conflicts=self._idempotency_conflicts,
            last_validation_ms=(
                self._last_result.validation_ms
                if self._last_result is not None
                else None
            ),
            average_validation_ms=(
                self._validation_ms_total / validations if validations else None
            ),
            last_validated_at=(
                self._last_result.validated_at
                if self._last_result is not None
                else None
            ),
        )

    def _validate(
        self,
        intent: DryRunOrderIntent,
        now: datetime,
        *,
        market_stream_connected: bool,
        kill_switch_engaged: bool,
    ) -> tuple[str, ...]:
        reasons: list[str] = []
        if kill_switch_engaged:
            reasons.append("kill_switch_engaged")
        if not market_stream_connected:
            reasons.append("market_stream_disconnected")
        if not intent.client_order_id.strip():
            reasons.append("client_order_id_missing")
        if not intent.market_id.strip():
            reasons.append("market_id_missing")
        if not intent.token_id.strip():
            reasons.append("token_id_missing")
        if intent.price <= 0 or intent.price >= 1:
            reasons.append("price_out_of_range")
        if intent.shares <= 0:
            reasons.append("shares_not_positive")
        # A risk-reducing full liquidation must never be blocked merely because
        # its proceeds grew above the original entry cap.
        if (
            intent.side is OrderSide.BUY
            and intent.notional > self.policy.max_order_notional
        ):
            reasons.append("order_notional_above_limit")
        if intent.available_depth < 0:
            reasons.append("available_depth_negative")

        if intent.created_at.tzinfo is None:
            reasons.append("created_at_not_timezone_aware")
        if intent.book_received_at is None:
            reasons.append("book_timestamp_missing")
        elif intent.book_received_at.tzinfo is None:
            reasons.append("book_timestamp_not_timezone_aware")
        else:
            book_age = (now - intent.book_received_at).total_seconds()
            if book_age < -1:
                reasons.append("book_timestamp_in_future")
            elif book_age > self.policy.max_book_age_seconds:
                reasons.append("orderbook_stale")

        if intent.time_in_force is TimeInForce.GTD:
            if intent.expires_at is None:
                reasons.append("gtd_expiration_missing")
            elif intent.expires_at.tzinfo is None:
                reasons.append("gtd_expiration_not_timezone_aware")
            elif intent.expires_at <= now:
                reasons.append("gtd_expired")
        elif intent.expires_at is not None:
            reasons.append("expiration_only_allowed_for_gtd")

        if (
            intent.time_in_force is TimeInForce.FOK
            and intent.available_depth < intent.shares
        ):
            reasons.append("fok_depth_insufficient")

        if intent.full_exit:
            if intent.side is not OrderSide.SELL:
                reasons.append("full_exit_must_sell")
            if (
                self.policy.require_full_exit_fok
                and intent.time_in_force is not TimeInForce.FOK
            ):
                reasons.append("full_exit_requires_fok")
            if intent.price != self.policy.final_exit_price:
                reasons.append("full_exit_price_mismatch")

        return tuple(sorted(set(reasons)))

    def _result(
        self,
        client_order_id: str,
        reasons: tuple[str, ...],
        validated_at: datetime,
        started: float,
        *,
        store: bool,
    ) -> DryRunOrderResult:
        del store  # Kept explicit so conflict results never enter the idempotency map.
        result = DryRunOrderResult(
            client_order_id=client_order_id,
            accepted=not reasons,
            reasons=reasons,
            validated_at=validated_at,
            validation_ms=(perf_counter() - started) * 1000,
        )
        if result.accepted:
            self._accepted_total += 1
        else:
            self._rejected_total += 1
        self._record_latency(result)
        return result

    def _record_latency(self, result: DryRunOrderResult) -> None:
        self._validation_ms_total += result.validation_ms
        self._last_result = result
