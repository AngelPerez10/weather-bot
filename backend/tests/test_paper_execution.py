from decimal import Decimal

from weather_trader.execution import PaperExecutionSimulator
from weather_trader.market_data import LocalOrderBook


def test_paper_execution_models_partial_fill_and_fee() -> None:
    book = LocalOrderBook("token")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "token",
            "bids": [],
            "asks": [{"price": "0.90", "size": "2"}, {"price": "0.92", "size": "1"}],
        }
    )
    result = PaperExecutionSimulator(Decimal("0.01")).buy(
        book, Decimal(4), Decimal("0.91")
    )
    assert result.filled_shares == Decimal(2)
    assert result.remaining_shares == Decimal(2)
    assert result.fills[0].fee == Decimal("0.0180")
