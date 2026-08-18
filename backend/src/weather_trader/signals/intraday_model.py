from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from .temperature_market import QuestionTemperatureRange, celsius_to_unit


class IntradayMaximumNoModel:
    """Conservative paper baseline for the remaining same-day maximum."""

    version = "intraday-remaining-rise-v1"

    _bands: tuple[tuple[int, dict[Decimal, Decimal]], ...] = (
        (
            12,
            {
                Decimal(0): Decimal("0.05"),
                Decimal(1): Decimal("0.15"),
                Decimal(2): Decimal("0.25"),
                Decimal(3): Decimal("0.25"),
                Decimal(4): Decimal("0.20"),
                Decimal(5): Decimal("0.10"),
            },
        ),
        (
            15,
            {
                Decimal(0): Decimal("0.20"),
                Decimal(1): Decimal("0.35"),
                Decimal(2): Decimal("0.25"),
                Decimal(3): Decimal("0.15"),
                Decimal(4): Decimal("0.05"),
            },
        ),
        (
            18,
            {
                Decimal(0): Decimal("0.45"),
                Decimal(1): Decimal("0.35"),
                Decimal(2): Decimal("0.15"),
                Decimal(3): Decimal("0.05"),
            },
        ),
        (
            21,
            {
                Decimal(0): Decimal("0.80"),
                Decimal(1): Decimal("0.17"),
                Decimal(2): Decimal("0.03"),
            },
        ),
        (
            24,
            {
                Decimal(0): Decimal("0.94"),
                Decimal(1): Decimal("0.05"),
                Decimal(2): Decimal("0.01"),
            },
        ),
    )

    def probability_no(
        self,
        *,
        represented: QuestionTemperatureRange,
        observed_maximum_celsius: Decimal,
        local_hour: int,
    ) -> Decimal:
        if represented.kind != "maximum" or not 0 <= local_hour <= 23:
            return Decimal("0.50")
        distribution = next(
            weights for end_hour, weights in self._bands if local_hour < end_hour
        )
        probability_yes = sum(
            (
                probability
                for increment, probability in distribution.items()
                if self._contains(
                    represented,
                    celsius_to_unit(
                        observed_maximum_celsius + increment, represented.unit
                    ).to_integral_value(rounding=ROUND_HALF_UP),
                )
            ),
            Decimal(0),
        )
        return Decimal(1) - probability_yes

    @staticmethod
    def _contains(represented: QuestionTemperatureRange, temperature: Decimal) -> bool:
        if represented.lower is not None and temperature < represented.lower:
            return False
        return represented.upper is None or temperature <= represented.upper
