from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from weather_trader.execution import (
    DryRunExecutionPolicy,
    DryRunExecutionRouter,
    DryRunOrderIntent,
    OrderSide,
    TimeInForce,
)

NOW = datetime(2026, 8, 16, 4, tzinfo=UTC)


def intent(**changes: object) -> DryRunOrderIntent:
    base = DryRunOrderIntent(
        client_order_id="entry-market-1",
        market_id="market-1",
        token_id="token-no",
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTD,
        price=Decimal("0.96"),
        shares=Decimal(10),
        created_at=NOW,
        book_received_at=NOW,
        available_depth=Decimal(20),
        expires_at=NOW + timedelta(seconds=30),
    )
    return replace(base, **changes)


def test_dry_run_accepts_fresh_bounded_entry_without_network_submission() -> None:
    router = DryRunExecutionRouter()

    result = router.submit(intent(), now=NOW, market_stream_connected=True)

    assert result.accepted is True
    assert result.network_submission_enabled is False
    assert router.snapshot().accepted_total == 1
    assert router.snapshot().accepted_entry_intents == 1


def test_dry_run_rejects_stale_or_disconnected_books() -> None:
    router = DryRunExecutionRouter()
    stale = intent(book_received_at=NOW - timedelta(seconds=3))

    result = router.submit(stale, now=NOW, market_stream_connected=False)

    assert result.accepted is False
    assert set(result.reasons) == {"market_stream_disconnected", "orderbook_stale"}


def test_full_exit_requires_fok_099_and_complete_depth() -> None:
    router = DryRunExecutionRouter(
        DryRunExecutionPolicy(max_order_notional=Decimal(100))
    )
    exit_intent = intent(
        client_order_id="exit-market-1",
        side=OrderSide.SELL,
        time_in_force=TimeInForce.FOK,
        price=Decimal("0.99"),
        shares=Decimal(20),
        available_depth=Decimal(19),
        expires_at=None,
        full_exit=True,
    )

    rejected = router.submit(exit_intent, now=NOW, market_stream_connected=True)
    accepted = DryRunExecutionRouter(
        DryRunExecutionPolicy(max_order_notional=Decimal(100))
    ).submit(
        replace(exit_intent, available_depth=Decimal(20)),
        now=NOW,
        market_stream_connected=True,
    )

    assert rejected.accepted is False
    assert "fok_depth_insufficient" in rejected.reasons
    assert accepted.accepted is True


def test_full_exit_is_not_blocked_by_entry_notional_cap() -> None:
    result = DryRunExecutionRouter().submit(
        intent(
            client_order_id="exit-large-winner",
            side=OrderSide.SELL,
            time_in_force=TimeInForce.FOK,
            price=Decimal("0.99"),
            shares=Decimal(25),
            available_depth=Decimal(25),
            expires_at=None,
            full_exit=True,
        ),
        now=NOW,
        market_stream_connected=True,
    )

    assert result.accepted is True


def test_client_order_id_is_idempotent_and_conflicts_fail_closed() -> None:
    router = DryRunExecutionRouter()
    original = intent()

    first = router.submit(original, now=NOW, market_stream_connected=True)
    replay = router.submit(original, now=NOW, market_stream_connected=True)
    conflict = router.submit(
        replace(original, price=Decimal("0.95")),
        now=NOW,
        market_stream_connected=True,
    )

    assert first.accepted is True
    assert replay.accepted is True
    assert replay.idempotent_replay is True
    assert conflict.accepted is False
    assert conflict.reasons == ("client_order_id_conflict",)
    assert router.snapshot().idempotency_conflicts == 1


def test_kill_switch_rejects_an_otherwise_valid_intent() -> None:
    result = DryRunExecutionRouter().submit(
        intent(),
        now=NOW,
        market_stream_connected=True,
        kill_switch_engaged=True,
    )

    assert result.accepted is False
    assert result.reasons == ("kill_switch_engaged",)
