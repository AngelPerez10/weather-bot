from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from weather_trader.domain.models import Observation


@dataclass(frozen=True)
class ReconciliationResult:
    observations: tuple[Observation, ...]
    disagreements: tuple[str, ...]


class ObservationReconciler:
    """Annotates source data without discarding it or silently choosing a winner."""

    def __init__(
        self,
        *,
        stale_after: timedelta = timedelta(minutes=15),
        max_change_per_minute: Decimal = Decimal("0.5"),
    ) -> None:
        self._stale_after = stale_after
        self._max_change_per_minute = max_change_per_minute

    def reconcile(self, observations: Sequence[Observation]) -> ReconciliationResult:
        if not observations:
            return ReconciliationResult((), ())
        ordered = sorted(
            observations, key=lambda item: (item.observed_at, item.received_at)
        )
        reconciled: list[Observation] = []
        disagreements: list[str] = []
        previous: Observation | None = None
        for observation in ordered:
            flags = set(observation.quality_flags)
            if observation.received_at - observation.observed_at > self._stale_after:
                flags.add("stale")
            corrected = observation.corrected
            if previous and observation.observed_at == previous.observed_at:
                if observation.temperature_celsius != previous.temperature_celsius:
                    flags.add("correction")
                    corrected = True
                    disagreements.append("same_timestamp_temperature_correction")
            elif previous:
                minutes = Decimal(
                    str(
                        (observation.observed_at - previous.observed_at).total_seconds()
                    )
                ) / Decimal(60)
                if minutes <= 0:
                    flags.add("out_of_order")
                else:
                    rate = (
                        abs(
                            observation.temperature_celsius
                            - previous.temperature_celsius
                        )
                        / minutes
                    )
                    if rate > self._max_change_per_minute:
                        flags.add("physically_improbable_jump")
                        disagreements.append("physically_improbable_jump")
            normalized = observation.model_copy(
                update={"quality_flags": tuple(sorted(flags)), "corrected": corrected}
            )
            reconciled.append(normalized)
            previous = normalized
        return ReconciliationResult(
            tuple(reconciled), tuple(sorted(set(disagreements)))
        )
