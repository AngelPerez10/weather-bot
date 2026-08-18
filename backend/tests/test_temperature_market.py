from decimal import Decimal

from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)


def test_maximum_range_is_impossible_only_after_buffered_breach() -> None:
    represented = TemperatureQuestionParser().parse(
        "Will the highest temperature in Paris be 23°C or below on August 7?"
    )
    assert represented is not None
    assert yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal(25),
        observed_minimum_celsius=Decimal(15),
    )
    assert not yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal(24),
        observed_minimum_celsius=Decimal(15),
    )


def test_minimum_range_uses_inverse_monotonic_bound() -> None:
    represented = TemperatureQuestionParser().parse(
        "Will the lowest temperature in Paris be 18°C or higher on August 7?"
    )
    assert represented is not None
    assert yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal(25),
        observed_minimum_celsius=Decimal(16),
    )


def test_open_ended_maximum_yes_becomes_certain_after_buffered_breach() -> None:
    represented = QuestionTemperatureRange(
        lower=Decimal(32), upper=None, unit="C", kind="maximum"
    )
    assert yes_is_monotonically_certain(
        represented,
        observed_maximum_celsius=Decimal(34),
        observed_minimum_celsius=Decimal(20),
    )


def test_exact_maximum_never_becomes_monotonically_certain() -> None:
    represented = QuestionTemperatureRange(
        lower=Decimal(32), upper=Decimal(32), unit="C", kind="maximum"
    )
    assert not yes_is_monotonically_certain(
        represented,
        observed_maximum_celsius=Decimal(34),
        observed_minimum_celsius=Decimal(20),
    )
