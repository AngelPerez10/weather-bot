from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class SignalInput:
    model_probability: Decimal
    ask_price: Decimal
    fees: Decimal
    expected_slippage: Decimal
    adverse_selection_penalty: Decimal
    data_uncertainty_penalty: Decimal
    weather_data_age_seconds: int
    resolution_confidence: Decimal
    exit_liquidity_satisfied: bool
    maximum_spread_satisfied: bool
    daily_loss_limit_reached: bool
    market_loss_limit_reached: bool
    station_disagreement: bool
    rules_unchanged: bool
    orderbook_synchronized: bool


@dataclass(frozen=True)
class SignalDecision:
    allowed: bool
    fair_price: Decimal
    net_edge: Decimal
    expected_value: Decimal
    reasons: tuple[str, ...]


class EntrySignalGate:
    """Fail-closed research signal gate. It cannot place an order."""

    def __init__(
        self,
        *,
        min_probability: Decimal = Decimal("0.94"),
        min_edge: Decimal = Decimal("0.025"),
        max_weather_age_seconds: int = 90,
    ) -> None:
        self._min_probability = min_probability
        self._min_edge = min_edge
        self._max_weather_age_seconds = max_weather_age_seconds

    def evaluate(self, signal: SignalInput) -> SignalDecision:
        costs = (
            signal.fees
            + signal.expected_slippage
            + signal.adverse_selection_penalty
            + signal.data_uncertainty_penalty
        )
        fair_price = signal.model_probability
        net_edge = fair_price - signal.ask_price - costs
        expected_value = (
            signal.model_probability * (Decimal(1) - signal.ask_price)
            - (Decimal(1) - signal.model_probability) * signal.ask_price
            - costs
        )
        reasons: list[str] = []
        if signal.model_probability < self._min_probability:
            reasons.append("model_probability_below_threshold")
        if net_edge < self._min_edge:
            reasons.append("net_edge_below_threshold")
        if expected_value <= 0:
            reasons.append("non_positive_expected_value")
        if signal.weather_data_age_seconds > self._max_weather_age_seconds:
            reasons.append("weather_data_stale")
        if signal.resolution_confidence < Decimal("0.98"):
            reasons.append("resolution_confidence_too_low")
        for condition, reason in (
            (not signal.exit_liquidity_satisfied, "exit_liquidity_insufficient"),
            (not signal.maximum_spread_satisfied, "spread_too_wide"),
            (signal.daily_loss_limit_reached, "daily_loss_limit_reached"),
            (signal.market_loss_limit_reached, "market_loss_limit_reached"),
            (signal.station_disagreement, "station_disagreement"),
            (not signal.rules_unchanged, "rules_changed"),
            (not signal.orderbook_synchronized, "orderbook_desynchronized"),
        ):
            if condition:
                reasons.append(reason)
        return SignalDecision(
            not reasons, fair_price, net_edge, expected_value, tuple(reasons)
        )
