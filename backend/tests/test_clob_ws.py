from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from snipe_bot.clob_ws import ClobBookFeed


def test_book_snapshot_and_price_changes_keep_best_ask() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    feed._connected = True
    feed.handle_message(
        {
            "event_type": "book",
            "asset_id": "token-1",
            "asks": [
                {"price": "0.99", "size": "20"},
                {"price": "0.98", "size": "10"},
            ],
        }
    )
    assert feed.get_many(["token-1"])["token-1"] == (0.98, 10.0)

    feed.handle_message(
        {
            "event_type": "price_change",
            "price_changes": [
                {"asset_id": "token-1", "price": "0.98", "size": "0", "side": "SELL"},
                {"asset_id": "token-1", "price": "0.985", "size": "7", "side": "SELL"},
            ],
        }
    )
    assert feed.get_many(["token-1"])["token-1"] == (0.985, 7.0)


def test_deep_price_change_does_not_rescan_or_replace_best_ask() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    feed._connected = True
    feed._replace_book(
        "token-1",
        [
            {"price": "0.60", "size": "8"},
            {"price": "0.70", "size": "12"},
        ],
    )

    with patch.object(feed, "_update_best", wraps=feed._update_best) as update_best:
        feed._change_level("token-1", "0.70", "20")

    update_best.assert_not_called()
    assert feed.get_many(["token-1"])["token-1"] == (0.60, 8.0)


def test_disconnected_feed_forces_rest_fallback() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    feed.handle_message(
        {
            "event_type": "book",
            "asset_id": "token-1",
            "asks": [{"price": "0.99", "size": "20"}],
        }
    )
    assert feed.get_many(["token-1"]) == {}


def test_empty_book_is_cached_without_repeated_rest_fallback() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    feed._connected = True
    feed.handle_message({"event_type": "book", "asset_id": "empty", "asks": []})
    assert feed.get_many(["empty"])["empty"] == (None, 0.0)


def test_health_reports_prewarmed_tokens() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    feed.set_tokens(["token-1", "token-2"])
    feed._connected = True
    feed._replace_book("token-1", [{"price": "0.98", "size": "5"}])

    assert feed.health() == {
        "connected": True,
        "subscribed_tokens": 2,
        "cached_tokens": 1,
        "reconnects": 0,
        "last_message_age_ms": None,
    }


@pytest.mark.asyncio
async def test_sell_book_change_wakes_waiter_immediately() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    waiter = __import__("asyncio").create_task(feed.wait_for_update(1.0))
    await __import__("asyncio").sleep(0)

    feed.handle_message(
        {
            "event_type": "book",
            "asset_id": "token-1",
            "asks": [{"price": "0.99", "size": "20"}],
        }
    )

    assert await waiter is True


@pytest.mark.asyncio
async def test_dynamic_subscription_only_sends_changes() -> None:
    feed = ClobBookFeed("wss://example.invalid")
    socket = AsyncMock()
    subscribed = {"old"}
    feed.set_tokens(["new"])

    task = __import__("asyncio").create_task(feed._subscription_loop(socket, subscribed))
    await __import__("asyncio").sleep(0)
    task.cancel()
    with pytest.raises(__import__("asyncio").CancelledError):
        await task

    assert socket.send.await_count == 2
