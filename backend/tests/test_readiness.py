from weather_trader.monitoring import LiveReadinessEvidence, evaluate_live_readiness


def test_live_readiness_stays_blocked_without_statistical_and_human_gates() -> None:
    report = evaluate_live_readiness(
        LiveReadinessEvidence(100, 30, False, False, False, False, False)
    )
    assert report.ready_for_manual_live_review is False
    assert report.execution_remains_disabled is True
    assert "fewer_than_500_simulated_markets" in report.blockers
    assert "human_approval_missing" in report.blockers
