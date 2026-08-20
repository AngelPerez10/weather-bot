from decimal import Decimal

from weather_trader.paper.analytics import PaperAnalytics


def test_calibration_uses_authoritative_resolution_and_is_persistent() -> None:
    analytics = PaperAnalytics()
    analytics.observe_resolution(
        probability=Decimal("0.99"),
        city="Munich",
        station_id="EDDM",
        success=False,
    )

    adjusted, samples, correction = analytics.calibrate(
        Decimal("0.999"), city="Munich", station_id="EDDM"
    )

    assert samples == 3
    assert correction > 0
    assert adjusted < Decimal("0.999")

    restored = PaperAnalytics()
    restored.restore(analytics.snapshot())
    assert restored.metrics()["calibration_samples"] == 3


def test_quick_exit_model_prefers_observed_short_closes() -> None:
    analytics = PaperAnalytics()
    analytics.observe_exit(
        trial_id="position-1",
        city="Munich",
        station_id="EDDM",
        entry_price=Decimal("0.97"),
        exit_price=Decimal("0.99"),
        hold_seconds=Decimal("3"),
    )
    probability, expected_seconds, samples = analytics.quick_exit_estimate(
        city="Munich", station_id="EDDM", entry_price=Decimal("0.97")
    )

    assert samples == 1
    assert probability > Decimal("0.25")
    assert expected_seconds < Decimal("300")


def test_quick_exit_model_counts_open_timeout_once_and_persists_it() -> None:
    analytics = PaperAnalytics()

    assert analytics.observe_quick_timeout(
        trial_id="position-slow",
        city="Denver",
        station_id="KBKF",
        entry_price=Decimal("0.87"),
        elapsed_seconds=Decimal("31"),
    )
    assert not analytics.observe_quick_timeout(
        trial_id="position-slow",
        city="Denver",
        station_id="KBKF",
        entry_price=Decimal("0.87"),
        elapsed_seconds=Decimal("60"),
    )

    restored = PaperAnalytics()
    restored.restore(analytics.snapshot())
    probability, expected_seconds, samples = restored.quick_exit_estimate(
        city="Denver", station_id="KBKF", entry_price=Decimal("0.87")
    )

    assert samples == 1
    assert probability < Decimal("0.25")
    assert expected_seconds == Decimal("900")
    assert restored.metrics()["quick_exit_failures"] == 1
