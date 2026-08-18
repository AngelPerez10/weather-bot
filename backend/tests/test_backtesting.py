from datetime import UTC, datetime, timedelta
from decimal import Decimal

from weather_trader.backtesting import (
    EventDrivenReplay,
    ReplayEvent,
    ScoredTrade,
    calculate_metrics,
)


def test_replay_never_releases_data_before_received_at() -> None:
    decision = datetime(2026, 8, 7, 12, tzinfo=UTC)
    event = ReplayEvent(
        decision - timedelta(minutes=5), decision + timedelta(seconds=1), "weather", {}
    )
    assert EventDrivenReplay([event]).available_at(decision) == ()


def test_backtest_metrics_include_calibration_and_tail_risk() -> None:
    trades = [
        ScoredTrade(Decimal("0.8"), 1, Decimal(1)),
        ScoredTrade(Decimal("0.7"), 0, Decimal(-2)),
    ]
    metrics = calculate_metrics(trades, Decimal(100))
    assert metrics.brier_score == Decimal("0.265")
    assert metrics.roi == Decimal("-0.01")
    assert metrics.maximum_drawdown == Decimal(2)
