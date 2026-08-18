from datetime import UTC, datetime, timedelta
from decimal import Decimal

from weather_trader.execution import PaperMakerSimulator


def test_paper_maker_respects_latency_queue_and_partial_fills() -> None:
    now = datetime(2026, 8, 7, tzinfo=UTC)
    simulator = PaperMakerSimulator(latency=timedelta(seconds=1))
    order = simulator.place(
        signal_id="signal",
        token_id="token",
        limit_price=Decimal("0.90"),
        shares=Decimal(5),
        queue_ahead_shares=Decimal(3),
        submitted_at=now,
    )
    order, fill = simulator.apply_aggressive_sell(
        order, traded_at=now, volume_at_price=Decimal(10)
    )
    assert fill is None
    order, fill = simulator.apply_aggressive_sell(
        order, traded_at=now + timedelta(seconds=1), volume_at_price=Decimal(5)
    )
    assert fill is not None and fill.shares == Decimal(2)
    assert order.remaining_shares == Decimal(3)
