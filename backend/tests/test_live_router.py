from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from weather_trader.execution import (
    DryRunOrderIntent,
    LiveExecutionConfig,
    LiveExecutionRouter,
    OrderSide,
    TimeInForce,
)


NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)


def config(**changes: object) -> LiveExecutionConfig:
    values: dict[str, object] = {
        "enabled": True,
        "manual_approval": True,
        "private_key": "test-key",
        "api_key": "test-api-key",
        "api_secret": "test-secret",
        "api_passphrase": "test-passphrase",
        "max_total_notional": Decimal("10"),
        "max_order_notional": Decimal("1"),
    }
    values.update(changes)
    return LiveExecutionConfig(**values)


def geoblock_client(blocked: bool = False) -> httpx.AsyncClient:
    """Answer the geoblock probe locally so tests never depend on the network."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"blocked": blocked, "ip": "0.0.0.0", "country": "MX"}
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def intent(**changes: object) -> DryRunOrderIntent:
    values: dict[str, object] = {
        "client_order_id": "entry-1",
        "market_id": "market-1",
        "token_id": "token-1",
        "side": OrderSide.BUY,
        "time_in_force": TimeInForce.GTC,
        "price": Decimal("0.80"),
        "shares": Decimal("1"),
        "created_at": NOW,
        "book_received_at": NOW,
        "available_depth": Decimal("10"),
    }
    values.update(changes)
    return DryRunOrderIntent(**values)


class FakeClobClient:
    def __init__(self) -> None:
        self.submitted: list[object] = []

    def create_and_post_order(self, *args: object, **kwargs: object) -> dict[str, str]:
        self.submitted.append((args, kwargs))
        return {"orderID": "remote-1", "status": "live"}

    def get_open_orders(self, **_: object) -> list[dict[str, str]]:
        return [{"id": "remote-1"}]

    def get_trades(self, **_: object) -> list[dict[str, str]]:
        return [{"id": "trade-1"}]


def test_live_router_is_closed_without_explicit_gates() -> None:
    router = LiveExecutionRouter(LiveExecutionConfig())

    assert "live_execution_disabled" in router.blockers()
    assert "manual_live_approval_missing" in router.blockers()


@pytest.mark.asyncio
async def test_live_router_submits_idempotently_with_canary_limit() -> None:
    client = FakeClobClient()
    router = LiveExecutionRouter(
        config(), client=client, http_client=geoblock_client()
    )

    first = await router.submit(intent(), market_stream_connected=True, now=NOW)
    replay = await router.submit(intent(), market_stream_connected=True, now=NOW)

    assert first.accepted is True
    assert first.remote_order_id == "remote-1"
    assert replay == first
    assert len(client.submitted) == 1
    assert (await router.reconcile())["ok"] is True


@pytest.mark.asyncio
async def test_live_router_captures_poly_api_exception_reason() -> None:
    from py_clob_client_v2.exceptions import PolyApiException

    class RejectingClobClient(FakeClobClient):
        def create_and_post_order(self, *args: object, **kwargs: object) -> dict[str, str]:
            raise PolyApiException(error_msg="insufficient balance")

    router = LiveExecutionRouter(
        config(), client=RejectingClobClient(), http_client=geoblock_client()
    )

    result = await router.submit(intent(), market_stream_connected=True, now=NOW)

    assert result.accepted is False
    assert result.reasons == ("clob_submission_failed",)
    assert router.snapshot()["last_error"] == "PolyApiException[None]: insufficient balance"


@pytest.mark.asyncio
async def test_live_router_rejects_stale_books_and_large_buy() -> None:
    router = LiveExecutionRouter(
        config(), client=FakeClobClient(), http_client=geoblock_client()
    )

    stale = await router.submit(
        intent(
            book_received_at=NOW - timedelta(seconds=5),
            price=Decimal("0.90"),
            shares=Decimal("2"),
        ),
        market_stream_connected=True,
        now=NOW,
    )

    assert stale.accepted is False
    assert "orderbook_stale" in stale.reasons
    assert "order_notional_above_canary_limit" in stale.reasons


@pytest.mark.asyncio
async def test_live_router_refuses_to_submit_from_a_restricted_region() -> None:
    client = FakeClobClient()
    router = LiveExecutionRouter(
        config(), client=client, http_client=geoblock_client(blocked=True)
    )

    result = await router.submit(intent(), market_stream_connected=True, now=NOW)

    # Polymarket would reject the order anyway; refusing here keeps the reason
    # legible instead of surfacing as an opaque submission failure.
    assert result.accepted is False
    assert "geoblock_region_restricted" in result.reasons
    assert client.submitted == []


@pytest.mark.asyncio
async def test_live_router_blocks_when_the_geoblock_check_cannot_be_answered() -> None:
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = FakeClobClient()
    router = LiveExecutionRouter(
        config(),
        client=client,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(failing)),
    )

    result = await router.submit(intent(), market_stream_connected=True, now=NOW)

    # An unanswered check must never read as permission to trade.
    assert result.accepted is False
    assert "geoblock_unverified" in result.reasons
    assert client.submitted == []
