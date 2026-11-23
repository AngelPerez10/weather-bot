from datetime import UTC, datetime, timedelta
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

    assert samples == 1
    assert correction > 0
    assert adjusted < Decimal("0.999")

    restored = PaperAnalytics()
    restored.restore(analytics.snapshot())
    assert restored.metrics()["calibration_samples"] == 1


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


def test_quick_exit_model_tracks_multiple_horizons_without_double_counting() -> None:
    analytics = PaperAnalytics()

    assert analytics.observe_horizon_timeouts(
        trial_id="position-horizons",
        city="Paris",
        station_id="LFPB",
        entry_price=Decimal("0.96"),
        elapsed_seconds=Decimal("16"),
    )
    analytics.observe_exit(
        trial_id="position-horizons",
        city="Paris",
        station_id="LFPB",
        entry_price=Decimal("0.96"),
        exit_price=Decimal("0.99"),
        hold_seconds=Decimal("45"),
    )

    restored = PaperAnalytics()
    restored.restore(analytics.snapshot())
    estimates = restored.quick_exit_horizon_estimates(
        city="Paris", station_id="LFPB", entry_price=Decimal("0.96")
    )
    metrics = restored.metrics()

    assert metrics["quick_exit_5s_samples"] == 1
    assert metrics["quick_exit_5s_successes"] == 0
    assert metrics["quick_exit_15s_samples"] == 1
    assert metrics["quick_exit_15s_successes"] == 0
    assert metrics["quick_exit_60s_samples"] == 1
    assert metrics["quick_exit_60s_successes"] == 1
    assert metrics["quick_exit_300s_samples"] == 1
    assert metrics["quick_exit_300s_successes"] == 1
    assert estimates[5][0] <= estimates[15][0] <= estimates[60][0] <= estimates[300][0]


def test_passive_book_trial_learns_99_without_a_position_and_persists() -> None:
    analytics = PaperAnalytics()
    started_at = datetime(2026, 8, 20, 12, tzinfo=UTC)

    assert analytics.observe_passive_candidate(
        token_id="token-passive",
        city="Paris",
        station_id="LFPB",
        entry_price=Decimal("0.96"),
        exit_bid_depth=Decimal(0),
        minimum_exit_shares=Decimal(5),
        observed_at=started_at,
        context_key="w1-d1-b1-q1-s1",
    )
    assert analytics.observe_passive_candidate(
        token_id="token-passive",
        city="Paris",
        station_id="LFPB",
        entry_price=Decimal("0.99"),
        exit_bid_depth=Decimal(10),
        minimum_exit_shares=Decimal(5),
        observed_at=started_at + timedelta(seconds=4),
        context_key="w0-d0-b0-q0-s0",
    )

    estimates = analytics.passive_exit_horizon_estimates(
        city="Paris",
        station_id="LFPB",
        entry_price=Decimal("0.96"),
        context_key="w1-d1-b1-q1-s1",
    )
    assert estimates[5][1] == 1
    assert estimates[5][0] > Decimal("0.05")
    assert analytics.metrics()["execution_samples"] == 0
    assert analytics.metrics()["passive_successes"] == 1

    restored = PaperAnalytics()
    restored.restore(analytics.snapshot())
    assert restored.metrics()["passive_quick_exit_5s_samples"] == 1
    assert restored.metrics()["passive_active_trials"] == 0


def test_passive_observer_can_advance_without_starting_inert_trial() -> None:
    analytics = PaperAnalytics()
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)

    changed = analytics.observe_passive_candidate(
        token_id="quiet-token",
        city="Paris",
        station_id="LFPB",
        entry_price=Decimal("0.96"),
        exit_bid_depth=Decimal(0),
        minimum_exit_shares=Decimal(5),
        observed_at=now,
        context_key="w1-d0-b0-q0-s0",
        start_new_trial=False,
    )

    assert changed is False
    assert analytics.metrics()["passive_active_trials"] == 0
    assert analytics.metrics()["passive_started"] == 0


def test_legacy_unconditioned_passive_samples_are_not_restored() -> None:
    analytics = PaperAnalytics()
    analytics.restore(
        {
            "passive_exits": {
                "global": {
                    "quick_trials": 3185,
                    "quick_reached_99": 0,
                    "horizon_trials": {"5": 3185},
                    "horizon_reached_99": {"5": 0},
                }
            },
            "passive_started": 3185,
            "passive_expired": 1475,
        }
    )

    metrics = analytics.metrics()
    assert metrics["passive_started"] == 0
    assert metrics["passive_expired"] == 0
    assert metrics["passive_quick_exit_5s_samples"] == 0


def test_a_single_resolution_win_barely_moves_the_probability() -> None:
    """Production 2026-09-11: the first (and only) resolution ever observed was
    a Guangzhou win at p=0.997, and every signal in the book was cut by the
    full 0.05 clamp for the next day -- 0.9972 read 0.9472, under the forecast
    lane's 0.95 bar. One agreeing result is not evidence of overconfidence."""

    analytics = PaperAnalytics()
    analytics.observe_resolution(
        probability=Decimal("0.9972"), city="Guangzhou", station_id="ZGGG", success=True
    )

    adjusted, samples, correction = analytics.calibrate(
        Decimal("0.9972"), city="Madrid", station_id="LEMD"
    )

    assert samples == 1
    assert correction < Decimal("0.001")
    assert adjusted > Decimal("0.996")


def test_a_perfect_track_record_at_high_confidence_is_not_penalised() -> None:
    """20 wins out of 20 at p~0.99 is exactly what p=0.99 predicts; the old
    0.5-centred Laplace prior still read it as a 95% hit rate and would have
    pushed a 0.997 signal under the 0.95 threshold on a flawless record."""

    analytics = PaperAnalytics()
    for _ in range(20):
        analytics.observe_resolution(
            probability=Decimal("0.99"), city="Madrid", station_id="LEMD", success=True
        )

    adjusted, _, correction = analytics.calibrate(
        Decimal("0.997"), city="Madrid", station_id="LEMD"
    )

    assert correction < Decimal("0.005")
    assert adjusted >= Decimal("0.995")


def test_a_real_losing_record_still_pulls_the_probability_down() -> None:
    analytics = PaperAnalytics()
    for index in range(20):
        analytics.observe_resolution(
            probability=Decimal("0.99"),
            city="Madrid",
            station_id="LEMD",
            success=index % 4 != 0,  # 15/20 against a 99% claim
        )

    adjusted, _, correction = analytics.calibrate(
        Decimal("0.997"), city="Madrid", station_id="LEMD"
    )

    assert correction > Decimal("0.04")
    assert adjusted < Decimal("0.96")


def test_calibration_corrects_each_probability_band_on_its_own() -> None:
    """2026-11-23 review: one hit rate per station pulled every probability
    toward it -- 20 wins at 0.97 lifted a raw 0.90 to 0.95 (past the entry
    floor) and pulled a sealed 0.999 under the 0.997 strict bar."""

    analytics = PaperAnalytics()
    for _ in range(20):
        analytics.observe_resolution(
            probability=Decimal("0.97"), city="Madrid", station_id="LEMD", success=True
        )

    def calibrated(raw: str) -> Decimal:
        return analytics.calibrate(Decimal(raw), city="Madrid", station_id="LEMD")[0]

    assert calibrated("0.90") == Decimal("0.90")
    assert calibrated("0.92") == Decimal("0.92")
    assert calibrated("0.999") == Decimal("0.999")
    # Its own band moves, but a clean record adds at most one point.
    assert Decimal("0.97") < calibrated("0.97") <= Decimal("0.98")
