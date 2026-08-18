"""Phase 4: calibrated probability distributions and explainable EV calculations."""

from .empirical_model import EmpiricalMaximumModel, explain_distribution
from .gate import EntrySignalGate, SignalDecision, SignalInput
from .outcomes import OutcomeParseError, TemperatureOutcomeParser, TemperatureRange

__all__ = [
    "EmpiricalMaximumModel",
    "EntrySignalGate",
    "OutcomeParseError",
    "SignalDecision",
    "SignalInput",
    "TemperatureOutcomeParser",
    "TemperatureRange",
    "explain_distribution",
]
