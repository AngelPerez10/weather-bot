from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from weather_trader.paper import PaperSignal, SignalAuditCompactor


def _signal(
    generated_at: datetime,
    *,
    ask_price: str = "0.94",
    allowed: bool = False,
    reasons: tuple[str, ...] = ("high_confidence_confirmation_required",),
) -> PaperSignal:
    return PaperSignal(
        signal_id=f"signal-{generated_at.timestamp()}-{ask_price}-{allowed}",
        market_id="market-1",
        token_id="token-1",
        title="Weather market",
        city="Paris",
        target_date=date(2026, 8, 10),
        outcome="No",
        generated_at=generated_at,
        model_probability=Decimal("0.991"),
        ask_price=Decimal(ask_price),
        fair_price=Decimal("0.995"),
        net_edge=Decimal("0.02"),
        expected_value=Decimal("0.01"),
        weather_age_seconds=30,
        observed_extreme=Decimal("27.2"),
        observed_unit="C",
        model_version="test-v1",
        allowed=allowed,
        reasons=reasons,
    )


def test_compactor_keeps_transitions_and_suppresses_identical_signals() -> None:
    now = datetime(2026, 8, 10, tzinfo=UTC)
    compactor = SignalAuditCompactor(timedelta(minutes=5))

    assert len(compactor.select([_signal(now)])) == 1
    assert compactor.select([_signal(now + timedelta(seconds=3))]) == ()
    assert (
        len(compactor.select([_signal(now + timedelta(seconds=6), ask_price="0.95")]))
        == 1
    )
    assert (
        len(compactor.select([_signal(now + timedelta(seconds=9), allowed=True)])) == 1
    )


def test_compactor_emits_heartbeat_for_unchanged_decision() -> None:
    now = datetime(2026, 8, 10, tzinfo=UTC)
    compactor = SignalAuditCompactor(timedelta(minutes=5))

    compactor.select([_signal(now)])

    assert compactor.select([_signal(now + timedelta(minutes=4, seconds=59))]) == ()
    assert len(compactor.select([_signal(now + timedelta(minutes=5))])) == 1
