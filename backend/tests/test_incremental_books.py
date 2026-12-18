import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from unittest.mock import AsyncMock

import httpx
from paper_engine_helpers import _candidate

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.market_data import ClobMarketDataClient, LocalOrderBook, MarketWebSocketClient
from weather_trader.market_data.projections import BookProjections, current_snapshot
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.runtime_parts.universe import MarketIndex
from weather_trader.signals.temperature_market import TemperatureQuestionParser


def _book(token, bid=".73", *, at=500):
    return LocalOrderBook(
        token,
        bids={D(bid): D(6)},
        asks={D(".92"): D(3)},
        synchronized=True,
        timestamp_ms=at,
        received_at_ms=at,
        validated_at_ms=at,
    )


def test_same_millisecond_change_invalidates_projection_and_raw_book_is_never_merged(monkeypatch):
    cache = BookProjections()
    no, yes = _book("no"), _book("yes")
    first, _ = cache.project(no, yes)
    assert first.best_ask == D(".27")
    assert no.best_ask == D(".92")
    first.asks.clear()
    no.validated_at_ms = 800
    second, _ = cache.project(no, yes)
    assert second.best_ask == D(".27")
    assert second.validated_at_ms == 800
    assert cache.hits == 1
    monkeypatch.setattr("weather_trader.market_data.order_book.time", lambda: 0.5)
    previous = yes.clone()
    yes.apply(
        {
            "event_type": "price_change",
            "timestamp": "500",
            "price_changes": [
                {"asset_id": "yes", "side": "BUY", "price": ".79", "size": "3"},
            ],
        }
    )
    latest = current_snapshot(yes, previous, 801)
    assert latest is not previous
    assert latest.received_at_ms == previous.received_at_ms
    third, _ = cache.project(no, latest)
    assert third.best_ask == D(".21")
    assert cache.misses == 2
    latest.synchronized = False
    assert cache.project(no, latest)[0].best_ask == D(".92")
    cache.retain(set())
    assert not cache._cache


def test_quiet_stream_cannot_undo_newer_rest_quote():
    old = _book("no", at=100)
    newer = _book("no", ".88", at=200)
    assert current_snapshot(old, newer, 300) is newer
    assert newer.best_bid == D(".88")
    assert newer.received_at_ms == 200 and newer.validated_at_ms == 300
    old.received_at_ms = 301  # A late arrival carries an older exchange mutation.
    assert current_snapshot(old, newer) is newer


def test_unknown_lot_or_invalid_depth_is_isolated_to_its_own_token():
    base = {
        "tick_size": ".001",
        "min_order_size": "5",
        "timestamp": "70",
        "bids": [{"price": ".51", "size": "1"}],
        "asks": [],
    }
    payload = [
        dict(base, asset_id="valid", asks=[{"price": "1.00", "size": "8"}]),
        dict(base, asset_id="empty-lot", min_order_size=None),
        dict(base, asset_id="bad-tick", tick_size="NaN"),
        dict(base, asset_id="invalid", bids=[{"price": ".2", "size": "Infinity"}]),
        dict(base, asset_id="no-depth", asks=None),
        dict(base, asset_id="over-par", asks=[{"price": "1.01", "size": "9"}]),
    ]
    books = ClobMarketDataClient._decode_books(
        httpx.Response(200, json=payload), {row["asset_id"] for row in payload}, 123
    )
    assert set(books) == {"valid"}
    assert books["valid"].tick_size == D(".001")
    assert books["valid"].best_ask == D("1.00")
    assert books["valid"].received_at_ms == 123


def test_reactor_times_first_message_of_batch_even_when_exchange_clock_is_fast(monkeypatch):
    client = MarketWebSocketClient()
    client.books["token"] = _book("token")
    clock = iter([20.5, 20.8, 21.5])
    monkeypatch.setattr("weather_trader.market_data.websocket.perf_counter", lambda: next(clock))
    message = json.dumps(
        {
            "event_type": "book",
            "asset_id": "token",
            "timestamp": "9999999999999",
            "bids": [],
            "asks": [],
        }
    )
    client.handle_message(message)
    client.handle_message(message)
    assert client.first_pending_at == 20.5
    assert client.drain_updated_token_ids() == {"token"}
    assert client.first_pending_at is None
    client.handle_message(message)
    assert client.first_pending_at == 21.5


async def test_tick_change_during_inflight_request_requires_new_metadata():
    runtime = DiscoveryRuntime(
        Settings(database_enabled=False, execution_mode="paper"), ReadModel()
    )
    now = datetime.now(UTC)
    try:
        runtime._request_books({"no", "yes"}, now)
        stream = runtime._market_stream
        stream.connected = True
        stream.books = {"no": _book("no"), "yes": _book("yes")}
        runtime._book_cache = {key: book.clone() for key, book in stream.books.items()}
        runtime._book_metadata = {"no", "yes"}

        async def old_response(_tokens):
            stream.handle_message(
                json.dumps(
                    {"event_type": "tick_size_change", "asset_id": "no", "new_tick_size": ".001"}
                )
            )
            return {"no": _book("no"), "yes": _book("yes")}

        runtime._clob.books = old_response
        await runtime._refresh_books(now)
        assert runtime._book_metadata == {"yes"}
        assert runtime._raw_book("no") is None
        assert "no" not in runtime._stream_update_candidates(stream, {"no"})[1]
        fixed = _book("no")
        fixed.tick_size = D(".001")
        runtime._clob.books = AsyncMock(return_value={"no": fixed})
        await runtime._refresh_books(now)
        runtime._clob.books.assert_awaited_once_with(["no"])
        assert runtime._book_metadata == {"yes", "no"}
        assert runtime._raw_book("no").tick_size == D(".001")
        stream.handle_message(
            json.dumps(
                {
                    "event_type": "price_change",
                    "timestamp": "490",
                    "price_changes": [
                        {"asset_id": "no", "side": "BUY", "price": ".5", "size": "1"}
                    ],
                }
            )
        )
        assert runtime._raw_book("no") is None
        assert runtime._book_metadata == {"yes"}
        assert stream.books["yes"].synchronized
    finally:
        await runtime._close_clients()


async def test_reconcile_only_new_tokens_does_not_replace_live_prices_or_accept_unsolicited_books():
    runtime = DiscoveryRuntime(
        Settings(database_enabled=False, execution_mode="paper"), ReadModel()
    )
    now = datetime.now(UTC)
    try:
        runtime._request_books({"no"}, now)
        runtime._book_cache["no"] = _book("no", ".85", at=500)
        runtime._clob.books = AsyncMock(
            return_value={
                "no": _book("no", ".80", at=400),
                "outside": _book("outside"),
            }
        )
        await runtime._refresh_books(now)
        assert runtime._book_metadata == {"no"}
        assert runtime._book_cache["no"].best_bid == D(".85")
        assert "outside" not in runtime._book_cache
        runtime._request_books({"no", "yes"}, now)
        runtime._clob.books.return_value = {"yes": _book("yes")}
        await runtime._refresh_books(now)
        runtime._clob.books.assert_awaited_with(["yes"])
        assert runtime._book_metadata == {"no", "yes"}
        runtime._request_books({"yes"}, now)
        assert "no" not in runtime._book_cache
    finally:
        await runtime._close_clients()


def test_index_obeys_local_midnight_without_waiting_for_gamma():
    now = datetime(2026, 8, 7, 21, 59, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    model = ReadModel()
    model.replace([(candidate.market, candidate.spec)])
    index = MarketIndex(model, TemperatureQuestionParser())
    count, rows = index.today(now)
    assert count == len(rows) == 1
    assert index.for_token("no") is rows[0] is index.for_token("yes")
    assert index.today(now + timedelta(minutes=1)) == (0, [])


def test_a_stale_or_future_quote_cannot_supply_complementary_liquidity():
    projections = BookProjections()
    no, yes = _book("no", at=8_000), _book("yes", at=7_950)
    # Mirroring is allowed when both are current. The earlier proof limits fills.
    left, right = projections.executable(no, yes, 8_000, 4_000)
    assert left.best_ask == right.best_ask == D(".27")
    assert left.validated_at_ms == right.validated_at_ms == 7_950
    assert no.best_ask == D(".92") and no.validated_at_ms == 8_000
    for stamp in (3999, 8001, None):
        yes.validated_at_ms = yes.received_at_ms = stamp
        # Even a fresh exchange clock cannot replace evidence of local receipt.
        yes.timestamp_ms = 8_000
        left, right = projections.executable(no, yes, 8_000, 4_000)
        assert left.best_ask == D(".92")
        assert right is None
    yes.validated_at_ms = 7_999
    left, _ = projections.executable(no, yes, 8_000, 4_000)
    assert left.best_ask == D(".27") and left.validated_at_ms == 7_999
    assert projections.hits == 1


async def test_cross_shard_reaction_uses_only_ready_books_and_actual_receipt_times():
    runtime = DiscoveryRuntime(
        Settings(database_enabled=False, execution_mode="paper"), ReadModel()
    )
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    try:
        a, b = MarketWebSocketClient(), MarketWebSocketClient()
        runtime._market_streams = [a, b]
        runtime._stream_by_token = {"no": a, "yes": b}
        runtime._book_metadata = {"no", "yes"}
        runtime._paper_outcome_pairs = dict.fromkeys(["no", "yes"], ("no", "yes"))
        for token, owner in runtime._stream_by_token.items():
            owner.connected = True
            owner.books[token] = _book(token, at=now_ms - 9_000)
            owner.last_message_at = now
        b.last_message_at = now - timedelta(seconds=8)
        runtime._refresh_stream_snapshots({"yes", "no"}, now)
        assert runtime._book_cache["yes"].validated_at_ms == now_ms - 8_000

        def quotes():
            return runtime._stream_update_candidates(a, {"no"})[1]

        assert quotes()["no"].best_ask == D(".92")
        assert "yes" not in quotes()
        b.last_message_at = now
        assert quotes()["no"].best_ask == D(".27")
        assert runtime._book_cache["no"].best_ask == D(".92")
        b.connected = False
        assert quotes()["no"].best_ask == D(".92")
        b.connected = True
        b.subscriptions.waiting.add("yes")
        assert "yes" not in quotes()
        assert quotes()["no"].best_ask == D(".92")
        b.subscriptions.received("yes")
        runtime._book_metadata.remove("yes")
        assert quotes()["no"].best_ask == D(".92")
        assert "yes" not in quotes()
    finally:
        await runtime._close_clients()
