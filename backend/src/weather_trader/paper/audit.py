from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal

from .models import PaperSignal


class SignalAuditCompactor:
    """Keep decision transitions while suppressing identical high-frequency signals."""

    def __init__(self, heartbeat: timedelta) -> None:
        self._heartbeat = heartbeat
        self._last: dict[str, tuple[tuple[object, ...], PaperSignal]] = {}

    def select(self, signals: Sequence[PaperSignal]) -> tuple[PaperSignal, ...]:
        selected: list[PaperSignal] = []
        for signal in signals:
            fingerprint = self._fingerprint(signal)
            previous = self._last.get(signal.token_id)
            if (
                previous is None
                or previous[0] != fingerprint
                or signal.generated_at - previous[1].generated_at >= self._heartbeat
            ):
                selected.append(signal)
                self._last[signal.token_id] = (fingerprint, signal)
        return tuple(selected)

    @staticmethod
    def _fingerprint(signal: PaperSignal) -> tuple[object, ...]:
        return (
            signal.allowed,
            signal.reasons,
            signal.model_version,
            signal.outcome,
            signal.ask_price.quantize(Decimal("0.01")),
            signal.fair_price.quantize(Decimal("0.01")),
            signal.model_probability.quantize(Decimal("0.001")),
            signal.observed_extreme.quantize(Decimal("0.1")),
            signal.first_mover_tier,
            signal.confirming_sources,
            signal.primary_source_disagreement,
        )
