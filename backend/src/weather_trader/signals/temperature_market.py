from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class QuestionTemperatureRange:
    lower: Decimal | None
    upper: Decimal | None
    unit: str
    kind: str


class TemperatureQuestionParser:
    """Parse the range represented by a binary daily-extreme question."""

    _between = re.compile(
        r"between\s+(-?\d+(?:\.\d+)?)\s*[-–]\s*(-?\d+(?:\.\d+)?)\s*°?([CF])",
        re.IGNORECASE,
    )
    _below = re.compile(
        r"(?:be\s+)?(-?\d+(?:\.\d+)?)\s*°?([CF])\s+or\s+(?:below|lower)",
        re.IGNORECASE,
    )
    _above = re.compile(
        r"(?:be\s+)?(-?\d+(?:\.\d+)?)\s*°?([CF])\s+or\s+(?:above|higher)",
        re.IGNORECASE,
    )
    _exact = re.compile(r"\bbe\s+(-?\d+(?:\.\d+)?)\s*°?([CF])\b", re.IGNORECASE)

    def parse(self, question: str) -> QuestionTemperatureRange | None:
        lowered = question.lower()
        kind = (
            "minimum"
            if any(word in lowered for word in ("lowest", "minimum"))
            else "maximum"
        )
        match = self._between.search(question)
        if match:
            return QuestionTemperatureRange(
                Decimal(match.group(1)),
                Decimal(match.group(2)),
                match.group(3).upper(),
                kind,
            )
        match = self._below.search(question)
        if match:
            return QuestionTemperatureRange(
                None, Decimal(match.group(1)), match.group(2).upper(), kind
            )
        match = self._above.search(question)
        if match:
            return QuestionTemperatureRange(
                Decimal(match.group(1)), None, match.group(2).upper(), kind
            )
        match = self._exact.search(question)
        if match:
            value = Decimal(match.group(1))
            return QuestionTemperatureRange(value, value, match.group(2).upper(), kind)
        return None


def celsius_to_unit(value: Decimal, unit: str) -> Decimal:
    return (
        value if unit.upper() == "C" else value * Decimal(9) / Decimal(5) + Decimal(32)
    )


def yes_is_monotonically_impossible(
    represented: QuestionTemperatureRange,
    *,
    observed_maximum_celsius: Decimal,
    observed_minimum_celsius: Decimal,
    correction_buffer: Decimal = Decimal(1),
) -> bool:
    """Use the monotonic daily extreme, with a correction/conversion buffer."""
    if represented.kind == "maximum" and represented.upper is not None:
        observed = celsius_to_unit(observed_maximum_celsius, represented.unit)
        return observed > represented.upper + correction_buffer
    if represented.kind == "minimum" and represented.lower is not None:
        observed = celsius_to_unit(observed_minimum_celsius, represented.unit)
        return observed < represented.lower - correction_buffer
    return False


def yes_is_monotonically_certain(
    represented: QuestionTemperatureRange,
    *,
    observed_maximum_celsius: Decimal,
    observed_minimum_celsius: Decimal,
    correction_buffer: Decimal = Decimal(1),
) -> bool:
    """Confirm open-ended YES outcomes after the observed extreme clears a buffer."""
    if (
        represented.kind == "maximum"
        and represented.lower is not None
        and represented.upper is None
    ):
        observed = celsius_to_unit(observed_maximum_celsius, represented.unit)
        return observed > represented.lower + correction_buffer
    if (
        represented.kind == "minimum"
        and represented.lower is None
        and represented.upper is not None
    ):
        observed = celsius_to_unit(observed_minimum_celsius, represented.unit)
        return observed < represented.upper - correction_buffer
    return False
