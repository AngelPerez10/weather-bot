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


def test_between_band_needs_a_full_degree_of_clearance_to_seal() -> None:
    """A one-degree-wide interim reading past a band edge is not a seal.

    Seattle 2026-09-02: the five-minute stream touched 69.8F (21.0C) on a
    68-69 band while the official hourly report never left 69. With the
    bounded buffer, only a reading a full degree clear of the band counts.
    """

    represented = TemperatureQuestionParser().parse(
        "Will the highest temperature in Seattle be between 68-69°F on September 2?"
    )
    assert represented is not None
    assert represented.lower == Decimal(68)
    assert represented.upper == Decimal(69)

    # 21.0C == 69.8F -> rounds to 70 but only 0.8F past the band edge.
    assert not yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal("21.0"),
        observed_minimum_celsius=Decimal(12),
        correction_buffer=Decimal("0.5"),
    )
    # 21.7C == 71.06F -> a clear degree past the band.
    assert yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal("21.7"),
        observed_minimum_celsius=Decimal(12),
        correction_buffer=Decimal("0.5"),
    )
    # Opting out (bounded_correction_buffer=None) restores the old behaviour.
    assert yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal("21.0"),
        observed_minimum_celsius=Decimal(12),
        correction_buffer=Decimal("0.5"),
        bounded_correction_buffer=None,
    )


def test_open_ended_band_is_untouched_by_the_bounded_buffer() -> None:
    represented = TemperatureQuestionParser().parse(
        "Will the highest temperature in Paris be 23°C or below on August 7?"
    )
    assert represented is not None
    # 24.6C is 1.6 past the edge: sealed under the default 1.0 buffer, and the
    # bounded widening must not apply to a one-sided band.
    assert yes_is_monotonically_impossible(
        represented,
        observed_maximum_celsius=Decimal("24.6"),
        observed_minimum_celsius=Decimal(15),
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
