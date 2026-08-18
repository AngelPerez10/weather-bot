from decimal import Decimal

from weather_trader.signals import EmpiricalMaximumModel, explain_distribution


def test_empirical_model_outputs_normalized_distribution_and_increase_tails() -> None:
    distribution = EmpiricalMaximumModel().predict(
        station_id="KJFK",
        observed_maximum=31,
        increment_counts={0: 50, 1: 30, 2: 20},
        data_freshness_seconds=20,
    )
    assert sum(distribution.probabilities.values()) == Decimal(1)
    assert distribution.probabilities == {
        31: Decimal("0.5"),
        32: Decimal("0.3"),
        33: Decimal("0.2"),
    }
    assert distribution.probability_increase_1_or_more == Decimal("0.5")
    assert distribution.probability_increase_2_or_more == Decimal("0.2")
    assert "most_likely_max=31" in explain_distribution(distribution)
