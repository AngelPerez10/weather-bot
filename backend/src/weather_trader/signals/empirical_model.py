from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from weather_trader.domain.models import TemperatureDistribution


class EmpiricalMaximumModel:
    """Baseline distribution from historical post-decision temperature increments."""

    version = "empirical-increment-v1"

    def predict(
        self,
        *,
        station_id: str,
        observed_maximum: int,
        increment_counts: dict[int, int],
        data_freshness_seconds: int,
    ) -> TemperatureDistribution:
        if not increment_counts or any(
            increment < 0 or count < 0 for increment, count in increment_counts.items()
        ):
            raise ValueError(
                "increment histogram must contain non-negative observations"
            )
        sample_size = sum(increment_counts.values())
        if sample_size <= 0:
            raise ValueError("increment histogram has no samples")
        denominator = Decimal(sample_size)
        increment_probabilities = {
            increment: Decimal(count) / denominator
            for increment, count in increment_counts.items()
        }
        final_probabilities: dict[int, Decimal] = {}
        for increment, probability in increment_probabilities.items():
            final_temperature = observed_maximum + increment
            final_probabilities[final_temperature] = (
                final_probabilities.get(final_temperature, Decimal(0)) + probability
            )
        p_no_increase = increment_probabilities.get(0, Decimal(0))
        p_increase_one = sum(
            (
                probability
                for increment, probability in increment_probabilities.items()
                if increment >= 1
            ),
            Decimal(0),
        )
        p_increase_two = sum(
            (
                probability
                for increment, probability in increment_probabilities.items()
                if increment >= 2
            ),
            Decimal(0),
        )
        confidence = min(Decimal(1), Decimal(sample_size) / Decimal(500))
        return TemperatureDistribution(
            generated_at=datetime.now(UTC),
            station_id=station_id,
            probabilities=dict(sorted(final_probabilities.items())),
            probability_no_further_increase=p_no_increase,
            probability_increase_1_or_more=p_increase_one,
            probability_increase_2_or_more=p_increase_two,
            model_version=self.version,
            data_freshness_seconds=data_freshness_seconds,
            confidence=confidence,
        )


def explain_distribution(distribution: TemperatureDistribution) -> tuple[str, ...]:
    most_likely = max(
        distribution.probabilities, key=distribution.probabilities.__getitem__
    )
    return (
        f"model={distribution.model_version}",
        f"station={distribution.station_id}",
        f"most_likely_max={most_likely}",
        f"p_increase_1_plus={distribution.probability_increase_1_or_more}",
        f"p_increase_2_plus={distribution.probability_increase_2_or_more}",
        f"freshness_seconds={distribution.data_freshness_seconds}",
        f"confidence={distribution.confidence}",
    )
