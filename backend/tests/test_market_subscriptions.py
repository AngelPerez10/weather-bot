"""Public socket routing and per-outcome recovery, including legacy messages."""

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from paper_engine_helpers import _candidate

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.market_data import MarketWebSocketClient
from weather_trader.market_data.subscriptions import SubscriptionChanges, plan_shards
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.runtime_parts.universe import MarketIndex
from weather_trader.signals.temperature_market import TemperatureQuestionParser


def _snapshot(token: str, seq: int | None, epoch: str = "session") -> str:
    return json.dumps(
        {
            "event_type": "book",
            "asset_id": token,
            "bids": [],
            "asks": [],
            "timestamp": 100,
            **({"epoch": epoch, "seq": seq} if seq is not None else {}),
        }
    )


def _change(token: str, seq: int | None, epoch: str = "session") -> dict:
    return {
        "asset_id": token,
        "side": "BUY",
        "price": ".9",
        "size": "4",
        **({"epoch": epoch, "seq": seq} if seq is not None else {}),
    }


def _send(client: MarketWebSocketClient, *changes: dict) -> None:
    client.handle_message(
        json.dumps(
            {
                "event_type": "price_change",
                "timestamp": 110,
                "price_changes": changes,
            }
        )
    )


def test_sequence_zero_mirrored_sides_and_duplicate_do_not_renew_receipt():
    client = MarketWebSocketClient()
    client.follow(("yes", "no"))
    for token in ("yes", "no"):
        client.handle_message(_snapshot(token, 0))
    _send(client, _change("yes", 1), _change("no", 1), _change("no", 2))
    assert client.books["no"].clone().sequence == 2
    assert client.books["yes"].sequence == 1
    book = client.books["no"]
    revision = book.revision
    version = client.update_version
    book.received_at_ms = 15
    _send(client, {**_change("no", 2), "size": 0})
    client.handle_message(_snapshot("no", 1))
    assert client.update_version == version
    assert book.best_bid == Decimal(".9")
    assert book.revision is revision and book.received_at_ms == 15


@pytest.mark.parametrize(
    "seq, epoch", [(44, "session"), (42, "other"), (None, ""), (-1, "session")]
)
async def test_gap_unsubscribes_then_rebuilds_only_the_broken_book(seq, epoch):
    invalidated = []
    client = MarketWebSocketClient(on_book_invalidated=invalidated.append)
    client.follow(("yes", "no"))
    active = client.subscriptions.initial()
    for token in active:
        client.handle_message(_snapshot(token, 41))
    _send(client, _change("no", seq, epoch))
    assert invalidated == ["no"]
    assert not client.books["no"].synchronized and client.books["yes"].synchronized
    _send(client, _change("no", 42))
    assert client.books["no"].best_bid is None
    sent = []

    async def capture(message):
        sent.append(json.loads(message))

    assert await client.subscriptions.reconcile(capture, active) == active
    assert sent == [
        {"operation": "unsubscribe", "assets_ids": ["no"]},
        {"operation": "subscribe", "assets_ids": ["no"]},
    ]
    assert client.subscriptions.waiting == {"no"}
    client.handle_message(_snapshot("no", 0, "new"))
    _send(client, _change("no", 1, "new"))
    assert client.books["no"].sequence == 1
    assert not client.subscriptions.waiting


def test_transition_from_legacy_messages_and_snapshot_reset_on_reconnect():
    client = MarketWebSocketClient()
    client.follow(("yes",))
    client.handle_message(_snapshot("yes", None))
    _send(client, _change("yes", None), _change("yes", 87))
    assert client.books["yes"].sequence == 87
    client.invalidate()
    client.subscriptions.initial()
    _send(client, _change("yes", 88))
    assert not client.books["yes"].synchronized
    client.handle_message(_snapshot("yes", None))
    assert client.books["yes"].sequence is None
    assert client.books["yes"].synchronized


async def test_updates_during_send_are_not_lost_or_resent_on_other_connections():
    plan = SubscriptionChanges()
    plan.change(["first", "other"])
    active = plan.initial()
    plan.change(["other", "next"])
    sent = []

    async def send(frame):
        sent.append(json.loads(frame))
        if len(sent) == 1:
            plan.change(["other", "next", "last"])

    active = await plan.reconcile(send, active)
    assert plan.wakeup.is_set()
    assert await plan.reconcile(send, active) == {"other", "next", "last"}
    assert sent == [
        {"operation": "unsubscribe", "assets_ids": ["first"]},
        {"operation": "subscribe", "assets_ids": ["next"]},
        {"operation": "subscribe", "assets_ids": ["last"]},
    ]
    assert plan.added == 2 and plan.removed == 1


async def test_listing_does_not_reconnect_existing_sockets(monkeypatch):
    async def listen(_self, _tokens, stop):
        await stop.wait()

    monkeypatch.setattr(MarketWebSocketClient, "run", listen)
    runtime = DiscoveryRuntime(
        Settings(database_enabled=False, execution_mode="paper", paper_market_stream_max_tokens=50),
        ReadModel(),
    )
    try:
        tokens = [f"token-{n:02d}" for n in range(60)]
        await runtime._ensure_market_stream(tokens)
        await asyncio.sleep(0)
        original = list(runtime._market_streams)
        tasks = list(runtime._market_stream_tasks)
        assert len(original) == 2
        book = original[0].books["token-01"]
        await runtime._ensure_market_stream(["earlier", *tokens])
        assert runtime._market_streams == original and runtime._market_stream_tasks == tasks
        assert original[0].books["token-01"] is book
        assert "earlier" in original[1].books
        await runtime._ensure_market_stream(tokens[:50])
        assert runtime._market_stream_tasks == [tasks[0]]
        assert tasks[1].done()
        await runtime._ensure_market_stream([])
        assert not runtime._market_streams and tasks[0].done()
    finally:
        await runtime._ensure_market_stream([])
        await runtime._close_clients()


def test_shards_keep_existing_membership_and_obey_capacity():
    previous = (("b", "c"), ("d", "e"))
    assert plan_shards(("a", "b", "c", "d", "e"), previous, 2) == [
        ("b", "c"),
        ("d", "e"),
        ("a",),
    ]
    assert plan_shards(("c", "d", "e", "f"), previous, 2) == [("c", "f"), ("d", "e")]


def test_one_token_mapping_to_two_markets_is_not_a_valid_price_source():
    now = datetime(2026, 8, 7, 18, tzinfo=UTC)
    first = _candidate(now, ".94", ".95")
    other = first.market.model_copy(update={"market_id": "other"})
    model = ReadModel()
    model.replace(
        [(first.market, first.spec), (other, first.spec.model_copy(update={"market_id": "other"}))]
    )
    index = MarketIndex(model, TemperatureQuestionParser())
    assert index.duplicate_tokens == {"yes", "no"}
    assert index.today(now) == (2, [])
    assert index.for_token("no") is None


async def test_lost_snapshot_retries_are_limited_to_one_per_heartbeat():
    client = MarketWebSocketClient()
    client.follow(("slow", "ready"))
    plan = client.subscriptions
    active = plan.initial()
    plan.check_missing()
    assert not plan.repair
    client.handle_message(_snapshot("ready", 0))
    bad = json.loads(_snapshot("slow", 0))
    bad["asks"] = None
    for _ in range(3):
        client.handle_message(json.dumps(bad))
    assert not plan.repair and not plan.wakeup.is_set()
    plan.check_missing()
    assert plan.repair == {"slow"} and plan.snapshot_retries == 1
    sent = []

    async def send(frame):
        sent.append(json.loads(frame))

    await plan.reconcile(send, active)
    assert [item["assets_ids"] for item in sent] == [["slow"], ["slow"]]
    client.handle_message(_snapshot("slow", 0))
    plan.check_missing()
    assert not plan.waiting and not plan.repair
    assert plan.snapshot_retries == 1


def test_grouping_by_close_avoids_reshuffling_healthy_connections():
    # Lexicographic token order would spread each day across both sockets.
    grouped = ("8", "2", "9", "6", "3", "0", "7", "5")
    first = tuple(plan_shards(grouped, (), 4))
    assert first == (grouped[:4], grouped[4:])
    later = (*grouped[4:], "new4", "new1", "new3", "new2")
    assert plan_shards(later, first, 4) == [later[4:], first[1]]
    assert plan_shards(("8", "8", "2", "8"), (), 2) == [("8", "2")]
