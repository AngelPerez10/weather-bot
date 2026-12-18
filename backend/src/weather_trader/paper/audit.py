from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal

from .models import PaperSignal


class SignalAuditCompactor:
    """Keep decision transitions while suppressing identical high-frequency signals."""

    def __init__(self, heartbeat: timedelta) -> None:
        self._heartbeat = heartbeat
        self._last: dict[str, tuple[tuple[object, ...], PaperSignal]] = {}
        self._recent_blocks: OrderedDict[str, PaperSignal] = OrderedDict()

    def recent_entry_blocks(self) -> list[PaperSignal]:
        return list(reversed(self._recent_blocks.values()))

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
                if signal.entry_block:
                    self._recent_blocks[signal.token_id] = signal
                    self._recent_blocks.move_to_end(signal.token_id)
                    if len(self._recent_blocks) > 12:
                        self._recent_blocks.popitem(last=False)
        return tuple(selected)

    @staticmethod
    def _fingerprint(signal: PaperSignal) -> tuple[object, ...]:
        if signal.entry_block:
            # An unchanged limit shouldn't rewrite the journal on every tick.
            return (
                signal.entry_block,
                signal.entry_budget.quantize(Decimal(".01"))
                if signal.entry_budget is not None
                else None,
                signal.entry_minimum_cost.quantize(Decimal(".01"))
                if signal.entry_minimum_cost is not None
                else None,
            )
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
