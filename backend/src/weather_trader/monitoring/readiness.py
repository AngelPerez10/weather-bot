from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LiveReadinessEvidence:
    simulated_markets: int
    validation_days: int
    out_of_sample_positive: bool
    calibration_acceptable: bool
    latency_sensitivity_acceptable: bool
    security_review_complete: bool
    human_approval: bool


@dataclass(frozen=True)
class LiveReadinessReport:
    ready_for_manual_live_review: bool
    blockers: tuple[str, ...]
    execution_remains_disabled: bool = True


def evaluate_live_readiness(evidence: LiveReadinessEvidence) -> LiveReadinessReport:
    blockers: list[str] = []
    if evidence.simulated_markets < 500:
        blockers.append("fewer_than_500_simulated_markets")
    if evidence.validation_days < 90:
        blockers.append("fewer_than_90_validation_days")
    for condition, reason in (
        (not evidence.out_of_sample_positive, "out_of_sample_result_not_positive"),
        (not evidence.calibration_acceptable, "calibration_not_acceptable"),
        (
            not evidence.latency_sensitivity_acceptable,
            "latency_sensitivity_not_acceptable",
        ),
        (not evidence.security_review_complete, "security_review_incomplete"),
        (not evidence.human_approval, "human_approval_missing"),
    ):
        if condition:
            blockers.append(reason)
    return LiveReadinessReport(not blockers, tuple(blockers))
