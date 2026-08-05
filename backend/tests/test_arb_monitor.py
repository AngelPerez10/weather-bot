from __future__ import annotations

from dataclasses import dataclass

import pytest

from snipe_bot.arb_monitor import (
    ArbMonitor,
    build_scan_events,
    classify_underround,
    edge_after_fees,
    estimate_fees,
    legs_support_notional,
    score_outcome_set,
)
from snipe_bot.config import Settings
from snipe_bot.polymarket import MarketCandidate

FEE = 0.05
BUFFER = 0.005
SLACK = 0.01
NOTIONAL = 25.0


def test_estimate_fees_and_edge():
    assert estimate_fees(0.90, FEE) == pytest.approx(0.045)
    assert edge_after_fees(0.90, FEE) == pytest.approx(0.055)


def test_classify_hit_when_edge_meets_buffer():
    # sum=0.90 → edge=0.055
    assert classify_underround(0.90, FEE, edge_buffer=BUFFER, near_miss_slack=SLACK) == "hit"


def test_classify_near_miss_in_band():
    # sum=0.9525 → fees=0.047625 → edge=0.000375
    assert classify_underround(0.9525, FEE, edge_buffer=BUFFER, near_miss_slack=SLACK) == "near_miss"


def test_classify_ignore_when_too_expensive():
    # sum=1.05 → edge negative beyond slack
    assert classify_underround(1.05, FEE, edge_buffer=BUFFER, near_miss_slack=SLACK) == "ignore"


def test_legs_support_notional_requires_depth_on_every_leg():
    # $25 at ask 0.50 needs 50 shares; 49 fails
    assert legs_support_notional([(0.50, 50.0), (0.48, 60.0)], NOTIONAL) is True
    assert legs_support_notional([(0.50, 49.0), (0.48, 60.0)], NOTIONAL) is False


def test_score_outcome_set_hit_with_depth():
    legs = [
        {"name": "Yes", "ask": 0.44, "ask_size": 100.0},
        {"name": "No", "ask": 0.44, "ask_size": 100.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["class"] == "hit"
    assert scored["kind_hint"] == "parity"
    assert scored["sum"] == pytest.approx(0.88)
    assert scored["edge"] == pytest.approx(edge_after_fees(0.88, FEE))
    assert scored["fees_est"] == pytest.approx(estimate_fees(0.88, FEE))


def test_score_outcome_set_depth_failure_is_not_hit():
    legs = [
        {"name": "Yes", "ask": 0.40, "ask_size": 10.0},  # only $4 depth
        {"name": "No", "ask": 0.40, "ask_size": 100.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is None


def test_score_outcome_set_returns_none_when_ask_missing():
    legs = [{"name": "Yes", "ask": 0.40, "ask_size": 100.0}]
    assert (
        score_outcome_set(
            legs,
            fee_rate=FEE,
            edge_buffer=BUFFER,
            near_miss_slack=SLACK,
            notional_usd=NOTIONAL,
        )
        is None
    )


def test_parity_binary_two_legs():
    legs = [
        {"name": "Yes", "ask": 0.45, "ask_size": 80.0},
        {"name": "No", "ask": 0.45, "ask_size": 80.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["class"] in {"hit", "near_miss", "ignore"}
    assert scored["kind_hint"] == "parity"
    assert len(scored["outcomes"]) == 2


def test_neg_risk_three_or_more_legs():
    legs = [
        {"name": "A", "ask": 0.30, "ask_size": 100.0},
        {"name": "B", "ask": 0.30, "ask_size": 100.0},
        {"name": "C", "ask": 0.30, "ask_size": 100.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["sum"] == pytest.approx(0.90)
    assert scored["class"] == "hit"
    assert scored["kind_hint"] == "neg_risk"
    assert len(scored["outcomes"]) == 3


@dataclass
class FakeBinary:
    kind: str  # "parity" | "neg_risk"
    title: str
    slug: str
    legs: list[dict]


def test_arb_monitor_counts_parity_hit():
    settings = Settings(
        arb_monitor_enabled=True,
        arb_taker_fee_rate=0.05,
        arb_edge_buffer=0.005,
        arb_near_miss_slack=0.01,
        arb_shadow_notional_usd=25.0,
    )
    monitor = ArbMonitor(settings)
    events = [
        FakeBinary(
            kind="parity",
            title="Test binary",
            slug="test-binary",
            legs=[
                {"token_id": "t-yes", "name": "Yes", "ask": 0.44, "ask_size": 100.0},
                {"token_id": "t-no", "name": "No", "ask": 0.44, "ask_size": 100.0},
            ],
        )
    ]
    asks = {"t-yes": (0.44, 100.0), "t-no": (0.44, 100.0)}
    monitor.scan(events, asks)
    stats = monitor.stats()
    assert stats["scans"] == 1
    assert stats["parity_hits"] == 1
    assert stats["neg_risk_hits"] == 0
    assert stats["positive_events_last_scan"] == 1
    assert stats["positive_event_scans"] == 1
    assert stats["exhaustive_events_last_scan"] == 1
    assert stats["best_last_scan"]["kind"] == "parity"
    assert stats["best_last_scan"]["edge"] > 0.005


def test_arb_monitor_counts_neg_risk_near_miss():
    settings = Settings()
    monitor = ArbMonitor(settings)
    near_miss_ask = 0.3175  # 3 × 0.3175 → sum 0.9525 → near_miss band
    events = [
        FakeBinary(
            kind="neg_risk",
            title="Three-way",
            slug="three-way",
            legs=[
                {"token_id": "a", "name": "A", "ask": near_miss_ask, "ask_size": 100.0},
                {"token_id": "b", "name": "B", "ask": near_miss_ask, "ask_size": 100.0},
                {"token_id": "c", "name": "C", "ask": near_miss_ask, "ask_size": 100.0},
            ],
        )
    ]
    asks = {"a": (near_miss_ask, 100.0), "b": (near_miss_ask, 100.0), "c": (near_miss_ask, 100.0)}
    monitor.scan(events, asks)
    stats = monitor.stats()
    assert stats["neg_risk_near_miss"] == 1
    assert stats["near_miss_last_scan"]["kind"] == "neg_risk"
    assert stats["exhaustive_events_last_scan"] == 1


def test_arb_monitor_ignore_counts_exhaustive_not_hit_or_near_miss():
    settings = Settings()
    monitor = ArbMonitor(settings)
    ignore_ask = 0.525  # 2 × 0.525 → sum 1.05 → ignore band
    events = [
        FakeBinary(
            kind="parity",
            title="Too expensive",
            slug="too-expensive",
            legs=[
                {"token_id": "t-yes", "name": "Yes", "ask": ignore_ask, "ask_size": 100.0},
                {"token_id": "t-no", "name": "No", "ask": ignore_ask, "ask_size": 100.0},
            ],
        )
    ]
    asks = {"t-yes": (ignore_ask, 100.0), "t-no": (ignore_ask, 100.0)}
    monitor.scan(events, asks)
    stats = monitor.stats()
    assert stats["exhaustive_events_last_scan"] == 1
    assert stats["parity_hits"] == 0
    assert stats["parity_near_miss"] == 0
    assert stats["neg_risk_hits"] == 0
    assert stats["neg_risk_near_miss"] == 0
    assert stats["positive_events_last_scan"] == 0
    assert stats["best_last_scan"] is None
    assert stats["near_miss_last_scan"] is None


def test_arb_monitor_depth_failed_hit_does_not_count():
    settings = Settings()
    monitor = ArbMonitor(settings)
    events = [
        FakeBinary(
            kind="parity",
            title="Thin book",
            slug="thin-book",
            legs=[
                {"token_id": "t-yes", "name": "Yes", "ask": 0.40, "ask_size": 10.0},
                {"token_id": "t-no", "name": "No", "ask": 0.40, "ask_size": 100.0},
            ],
        )
    ]
    asks = {"t-yes": (0.40, 10.0), "t-no": (0.40, 100.0)}
    monitor.scan(events, asks)
    stats = monitor.stats()
    assert stats["parity_hits"] == 0
    assert stats["parity_near_miss"] == 0
    assert stats["neg_risk_near_miss"] == 0
    assert stats["positive_events_last_scan"] == 0
    assert stats["exhaustive_events_last_scan"] == 0
    assert stats["best_last_scan"] is None
    assert stats["near_miss_last_scan"] is None


def test_build_scan_events_binary_and_neg_risk():
    binary = [
        MarketCandidate(
            condition_id="cond-bin",
            token_id="tok-yes",
            outcome="Yes",
            title="Will it rain?",
            slug="will-it-rain",
            event_slug="will-it-rain-event",
            category="sports",
        ),
        MarketCandidate(
            condition_id="cond-bin",
            token_id="tok-no",
            outcome="No",
            title="Will it rain?",
            slug="will-it-rain",
            event_slug="will-it-rain-event",
            category="sports",
        ),
    ]
    multi = [
        MarketCandidate(
            condition_id="cond-a",
            token_id="tok-a",
            outcome="A wins",
            title="Who wins the cup?",
            slug="who-wins",
            event_slug="cup-final",
            category="sports",
        ),
        MarketCandidate(
            condition_id="cond-b",
            token_id="tok-b",
            outcome="B wins",
            title="Who wins the cup?",
            slug="who-wins",
            event_slug="cup-final",
            category="sports",
        ),
        MarketCandidate(
            condition_id="cond-c",
            token_id="tok-c",
            outcome="Draw",
            title="Who wins the cup?",
            slug="who-wins",
            event_slug="cup-final",
            category="sports",
        ),
    ]
    events = build_scan_events(binary + multi)
    kinds = {event["kind"] for event in events}
    assert "parity" in kinds
    assert "neg_risk" in kinds
    parity = next(e for e in events if e["kind"] == "parity")
    assert len(parity["legs"]) == 2
    neg_risk = next(e for e in events if e["kind"] == "neg_risk")
    assert len(neg_risk["legs"]) >= 3
