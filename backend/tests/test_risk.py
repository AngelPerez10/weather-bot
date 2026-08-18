from decimal import Decimal

from weather_trader.risk import RiskGate, RiskSnapshot


def test_risk_gate_blocks_city_and_daily_loss_breaches() -> None:
    snapshot = RiskSnapshot(
        Decimal(1000), Decimal(0), Decimal(9), Decimal(0), Decimal(15), Decimal(0)
    )
    decision = RiskGate().evaluate(snapshot, Decimal(2), Decimal(2))
    assert decision.allowed is False
    assert {"city_risk_limit", "daily_realized_loss_limit"} <= set(decision.reasons)
