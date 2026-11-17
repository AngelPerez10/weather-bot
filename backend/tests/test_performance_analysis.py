from decimal import Decimal

import pytest

from weather_trader.analysis.performance import (
    Outcome,
    bin_shape,
    blocker_signature,
    brier,
    by_reason,
    dedupe_hourly,
    hour_bucket,
    join_outcomes,
    lane_of,
    local_hour,
    near_misses,
    reliability,
    resolution_from_payload,
    summarize,
    wilson_interval,
)


def signal(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "market_id": "m1",
        "token_id": "t1",
        "title": "Will the highest temperature in Austin be 90°F on November 16?",
        "outcome": "No",
        "model_probability": "0.90",
        "ask_price": "0.80",
        "generated_at": "2026-11-16T15:10:00Z",
        "allowed": False,
        "reasons": ["net_edge_below_threshold"],
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("title", "shape"),
    [
        ("Will the highest temperature in Busan be 20°C on November 17?", "exact"),
        ("Will the highest temperature in Austin be between 42-43°F on November 16?", "band"),
        ("Will the highest temperature in Sao Paulo be 30°C or higher on November 16?", "upper"),
        ("Will the highest temperature in Hong Kong be 21°C or below on November 16?", "lower"),
    ],
)
def test_bin_shape_reads_the_question(title: str, shape: str) -> None:
    assert bin_shape(title) == shape


def test_lane_of_separates_max_and_min() -> None:
    assert lane_of("Will the lowest temperature in Denver be 40°F") == "min"
    assert lane_of("Will the highest temperature in Denver be 40°F") == "max"


def test_resolution_requires_a_closed_unambiguous_winner() -> None:
    final = {"id": "7", "closed": True, "outcomes": '["Yes","No"]', "outcomePrices": '["0","1"]'}
    assert resolution_from_payload(final) == {"market_id": "7", "winner": "No"}
    assert resolution_from_payload({**final, "closed": False}) is None
    assert resolution_from_payload({**final, "outcomePrices": '["0.4","0.6"]'}) is None
    assert resolution_from_payload({**final, "outcomePrices": '["1","1"]'}) is None
    assert resolution_from_payload({**final, "outcomePrices": "not json"}) is None


def test_join_marks_a_win_only_when_the_signal_side_won() -> None:
    rows = [signal(outcome="No"), signal(outcome="Yes", signal_id="y")]
    outcomes = join_outcomes(rows, {"m1": "No"})
    assert [item.won for item in outcomes] == [True, False]
    assert join_outcomes(rows, {}) == []


def test_per_share_pnl_includes_the_taker_fee() -> None:
    win = Outcome(signal(), 0.9, Decimal("0.80"), True)
    loss = Outcome(signal(), 0.9, Decimal("0.80"), False)
    fee = Decimal("0.05") * Decimal("0.80") * Decimal("0.20")
    assert win.per_share_pnl == Decimal("0.20") - fee
    assert loss.per_share_pnl == Decimal("-0.80") - fee
    assert Outcome(signal(), 0.9, None, True).per_share_pnl is None


def test_roi_is_profit_over_capital_at_risk() -> None:
    outcomes = [Outcome(signal(), 0.9, Decimal("0.50"), won) for won in (True, False)]
    stats = summarize("x", outcomes)
    fee = Decimal("0.05") * Decimal("0.25")
    assert stats.n == 2 and stats.wins == 1
    assert stats.roi == pytest.approx(float((Decimal(0) - 2 * fee) / Decimal("1.00")))


def test_wilson_interval_is_wide_for_tiny_samples_and_narrow_for_big_ones() -> None:
    small_low, small_high = wilson_interval(2, 2)
    big_low, big_high = wilson_interval(200, 200)
    assert small_high - small_low > 0.5
    assert big_high - big_low < 0.05
    assert wilson_interval(0, 0) == (0.0, 1.0)


def test_reliability_exposes_overconfidence() -> None:
    outcomes = [Outcome(signal(), 0.97, Decimal("0.9"), won) for won in [True] * 8 + [False] * 2]
    (only,) = reliability(outcomes)
    assert only.n == 10
    assert only.mean_probability == pytest.approx(0.97)
    assert only.hit_rate == pytest.approx(0.8)
    assert only.gap < 0  # claimed 97%, delivered 80%


def test_brier_scores_perfect_and_worst_forecasts() -> None:
    assert brier([Outcome(signal(), 1.0, None, True)]) == 0.0
    assert brier([Outcome(signal(), 1.0, None, False)]) == 1.0
    assert brier([]) is None


def test_dedupe_keeps_the_latest_signal_per_token_per_hour() -> None:
    rows = [
        signal(generated_at="2026-11-16T15:10:00Z", model_probability="0.5"),
        signal(generated_at="2026-11-16T15:50:00Z", model_probability="0.9"),
        signal(generated_at="2026-11-16T16:05:00Z", model_probability="0.7"),
        signal(token_id="t2", generated_at="2026-11-16T15:20:00Z"),
    ]
    kept = dedupe_hourly(rows)
    assert len(kept) == 3
    assert {row["model_probability"] for row in kept if row["token_id"] == "t1"} == {"0.9", "0.7"}


def test_local_hour_uses_the_market_timezone() -> None:
    assert local_hour("2026-11-16T15:10:00Z", "America/Chicago") == 9
    assert local_hour("2026-11-16T15:10:00Z", "") is None
    assert local_hour("2026-11-16T15:10:00Z", "Not/AZone") is None
    assert hour_bucket(9) == "06-09" and hour_bucket(None) == "sin zona"


def test_by_reason_skips_allowed_signals_and_counts_each_reason() -> None:
    blocked = Outcome(signal(reasons=["a", "b"]), 0.9, Decimal("0.8"), True)
    allowed = Outcome(signal(allowed=True, reasons=["a"]), 0.9, Decimal("0.8"), True)
    stats = {item.label: item for item in by_reason([blocked, allowed])}
    assert stats["a"].n == 1 and stats["b"].n == 1


def test_near_misses_keep_only_positive_edge_favoured_few_blocker_signals() -> None:
    keep = signal(net_edge="0.04", reasons=["b", "a"])
    rows = [
        keep,
        signal(net_edge="0.04", allowed=True, reasons=["a"]),  # already a bet
        signal(net_edge="-0.01", reasons=["a"]),  # no edge
        signal(net_edge="0.04", model_probability="0.30", reasons=["a"]),  # not favoured
        signal(net_edge="0.04", reasons=["a", "b", "c"]),  # too many gates
        signal(net_edge="0.04", reasons=[]),  # nothing blocked it
    ]
    groups = near_misses(rows)
    assert groups == {("a", "b"): [keep]}
    assert blocker_signature(keep) == ("a", "b")
    assert blocker_signature({"reasons": None}) == ()
