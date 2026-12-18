import json

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from weather_trader.market_data import LocalOrderBook, MarketWebSocketClient
from weather_trader.market_data import websocket as websocket_module


def test_market_websocket_routes_snapshot_and_invalidates_on_disconnect() -> None:
    client = MarketWebSocketClient()
    client.books = {"token": LocalOrderBook("token")}
    client.handle_message(
        json.dumps(
            {
                "event_type": "book",
                "asset_id": "token",
                "bids": [{"price": "0.5", "size": "1"}],
                "asks": [],
                "timestamp": "1",
            }
        )
    )
    assert client.books["token"].synchronized is True
    assert client.update_version == 1
    assert client.drain_updated_token_ids() == {"token"}
    assert client.drain_updated_token_ids() == set()
    client.invalidate()
    assert client.books["token"].synchronized is False


def test_market_websocket_records_auditable_trade_events() -> None:
    client = MarketWebSocketClient()
    client.books = {"token": LocalOrderBook("token")}
    client.handle_message(
        json.dumps(
            {
                "event_type": "last_trade_price",
                "asset_id": "token",
                "price": "0.94",
                "size": "8.5",
                "side": "SELL",
                "timestamp": "1786132815000",
            }
        )
    )
    trades = client.drain_trades()
    assert len(trades) == 1
    assert str(trades[0].price) == "0.94"
    assert trades[0].side == "SELL"
    assert client.drain_trades() == []
    assert client.update_version == 1
    assert client.drain_updated_token_ids() == {"token"}


def test_market_websocket_ignores_protocol_heartbeat_text() -> None:
    client = MarketWebSocketClient()
    client.books = {"token": LocalOrderBook("token")}

    client.handle_message("PONG")

    assert client.update_version == 0
    assert client.drain_updated_token_ids() == set()


def test_out_of_order_token_is_isolated_without_invalidating_shard() -> None:
    client = MarketWebSocketClient()
    client.books = {
        "bad": LocalOrderBook("bad"),
        "good": LocalOrderBook("good"),
    }
    for token_id in client.books:
        client.handle_message(
            json.dumps(
                {
                    "event_type": "book",
                    "asset_id": token_id,
                    "bids": [{"price": "0.5", "size": "1"}],
                    "asks": [],
                    "timestamp": "10",
                }
            )
        )

    client.handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": "9",
                "price_changes": [
                    {"asset_id": "bad", "side": "BUY", "price": "0.5", "size": "2"}
                ],
            }
        )
    )

    assert client.books["bad"].synchronized is False
    assert client.books["good"].synchronized is True
    assert client.desync_count == 1
    assert client.reconnect_count == 0


@pytest.mark.asyncio
async def test_market_websocket_retries_rejected_handshake(monkeypatch) -> None:
    attempts = 0
    stop = websocket_module.asyncio.Event()

    class FakeSocket:
        async def send(self, _message: str) -> None:
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            stop.set()
            raise StopAsyncIteration

    class FakeConnection:
        async def __aenter__(self):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise InvalidStatus(Response(503, "Service Unavailable", Headers()))
            return FakeSocket()

        async def __aexit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(websocket_module, "connect", lambda *_args, **_kwargs: FakeConnection())
    client = MarketWebSocketClient(
        reconnect_delay_seconds=0.001,
        reconnect_delay_max_seconds=0.001,
    )

    await client.run(["token"], stop)

    assert attempts == 2
    assert client.reconnect_count == 1
    assert client.last_error is None
    assert client.last_disconnect == "InvalidStatus"
    assert client.last_disconnect_at is not None
