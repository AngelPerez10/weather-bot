from datetime import UTC, datetime, timedelta
from decimal import Decimal

from weather_trader.execution import ShadowProposalEngine
from weather_trader.risk import RiskDecision
from weather_trader.signals import SignalDecision


def test_shadow_engine_creates_proposal_but_never_order() -> None:
    now = datetime(2026, 8, 7, tzinfo=UTC)
    signal = SignalDecision(True, Decimal("0.97"), Decimal("0.05"), Decimal("0.04"), ())
    proposal = ShadowProposalEngine().create(
        signal_id="signal",
        market_id="market",
        token_id="token",
        generated_at=now,
        expires_at=now + timedelta(seconds=30),
        limit_price=Decimal("0.92"),
        shares=Decimal(1),
        signal=signal,
        risk=RiskDecision(True, ()),
        explanation=("paper validated",),
    )
    assert proposal is not None
    assert proposal.status == "PROPOSED_NOT_SENT"
