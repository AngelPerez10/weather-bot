from decimal import Decimal

import pytest

from weather_trader.market_data import (
    LocalOrderBook,
    OrderBookDesynchronizedError,
    merge_complementary_liquidity,
)


def test_snapshot_and_deltas_rebuild_order_book() -> None:
    book = LocalOrderBook("token")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "token",
            "bids": [{"price": "0.5", "size": "10"}],
            "asks": [{"price": "0.6", "size": "4"}],
            "hash": "snapshot",
            "timestamp": "1",
        }
    )
    book.apply(
        {
            "event_type": "price_change",
            "timestamp": "2",
            "price_changes": [
                {"asset_id": "token", "side": "BUY", "price": "0.55", "size": "3"},
                {"asset_id": "token", "side": "SELL", "price": "0.6", "size": "0"},
            ],
        }
    )
    assert book.best_bid == Decimal("0.55")
    assert book.best_ask is None
    assert book.timestamp_ms == 2
    assert book.validated_at_ms == book.received_at_ms


def test_clone_preserves_websocket_validation_timestamp() -> None:
    book = LocalOrderBook("token", validated_at_ms=1234, synchronized=True)

    assert book.clone().validated_at_ms == 1234


def test_delta_before_snapshot_fails_closed() -> None:
    with pytest.raises(OrderBookDesynchronizedError):
        LocalOrderBook("token").apply(
            {"event_type": "price_change", "price_changes": []}
        )


def test_order_book_microstructure_metrics() -> None:
    book = LocalOrderBook("token")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "token",
            "bids": [{"price": "0.48", "size": "10"}],
            "asks": [{"price": "0.50", "size": "2"}, {"price": "0.52", "size": "3"}],
        }
    )
    assert book.average_buy_price(Decimal(4)) == Decimal("0.51")
    assert book.expected_buy_slippage(Decimal(4)) == Decimal("0.01")
    assert book.imbalance() == Decimal(5) / Decimal(15)
    assert book.ask_depth_between(Decimal("0.49"), Decimal("0.51")) == Decimal(2)
    assert book.ask_depth_at_or_below(Decimal("0.51")) == Decimal(2)
    assert book.ask_depth_at_price(Decimal("0.50")) == Decimal(2)


def test_complementary_ask_creates_real_synthetic_exit_bid() -> None:
    no_book = LocalOrderBook("no")
    yes_book = LocalOrderBook("yes")
    no_book.apply(
        {
            "event_type": "book",
            "asset_id": "no",
            "bids": [{"price": ".79", "size": "25"}],
            "asks": [{"price": ".80", "size": "25"}],
            "timestamp": 1,
        }
    )
    yes_book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [],
            "asks": [{"price": ".01", "size": "20"}],
            "timestamp": 1,
        }
    )

    merge_complementary_liquidity(no_book, yes_book)

    assert no_book.bids[Decimal(".99")] == Decimal(20)
    assert no_book.bid_depth_at_or_above(Decimal(".99")) == Decimal(20)
