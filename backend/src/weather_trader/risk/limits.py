from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class RiskLimits:
    max_bankroll_risk_per_market: Decimal = Decimal("0.005")
    max_bankroll_risk_per_city: Decimal = Decimal("0.01")
    max_total_open_risk: Decimal = Decimal("0.03")
    max_daily_realized_loss: Decimal = Decimal("0.015")
    max_daily_drawdown: Decimal = Decimal("0.02")
    max_order_notional: Decimal = Decimal(25)


@dataclass(frozen=True)
class RiskSnapshot:
    bankroll: Decimal
    market_open_risk: Decimal
    city_open_risk: Decimal
    total_open_risk: Decimal
    daily_realized_loss: Decimal
    daily_drawdown: Decimal


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reasons: tuple[str, ...]


class RiskGate:
    """Absolute risk limits override model confidence and expected value."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        self._limits = limits or RiskLimits()

    def evaluate(
        self,
        snapshot: RiskSnapshot,
        proposed_max_loss: Decimal,
        proposed_notional: Decimal,
    ) -> RiskDecision:
        if snapshot.bankroll <= 0:
            return RiskDecision(False, ("non_positive_bankroll",))
        reasons: list[str] = []
        bankroll = snapshot.bankroll
        if proposed_notional > self._limits.max_order_notional:
            reasons.append("order_notional_limit")
        if (
            snapshot.market_open_risk + proposed_max_loss
            > bankroll * self._limits.max_bankroll_risk_per_market
        ):
            reasons.append("market_risk_limit")
        if (
            snapshot.city_open_risk + proposed_max_loss
            > bankroll * self._limits.max_bankroll_risk_per_city
        ):
            reasons.append("city_risk_limit")
        if (
            snapshot.total_open_risk + proposed_max_loss
            > bankroll * self._limits.max_total_open_risk
        ):
            reasons.append("total_open_risk_limit")
        if (
            snapshot.daily_realized_loss
            >= bankroll * self._limits.max_daily_realized_loss
        ):
            reasons.append("daily_realized_loss_limit")
        if snapshot.daily_drawdown >= bankroll * self._limits.max_daily_drawdown:
            reasons.append("daily_drawdown_limit")
        return RiskDecision(not reasons, tuple(reasons))
