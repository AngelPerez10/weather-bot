from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache


@dataclass(frozen=True)
class QuestionTemperatureRange:
    lower: Decimal | None
    upper: Decimal | None
    unit: str
    kind: str


_BETWEEN = re.compile(
    r"between\s+(-?\d+(?:\.\d+)?)\s*[-–]\s*(-?\d+(?:\.\d+)?)\s*°?([CF])",
    re.IGNORECASE,
)
_BELOW = re.compile(
    r"(?:be\s+)?(-?\d+(?:\.\d+)?)\s*°?([CF])\s+or\s+(?:below|lower)",
    re.IGNORECASE,
)
_ABOVE = re.compile(
    r"(?:be\s+)?(-?\d+(?:\.\d+)?)\s*°?([CF])\s+or\s+(?:above|higher)",
    re.IGNORECASE,
)
_EXACT = re.compile(r"\bbe\s+(-?\d+(?:\.\d+)?)\s*°?([CF])\b", re.IGNORECASE)


@lru_cache(maxsize=8192)
def _parse_question(question: str) -> QuestionTemperatureRange | None:
    lowered = question.lower()
    kind = (
        "minimum"
        if any(word in lowered for word in ("lowest", "minimum"))
        else "maximum"
    )
    match = _BETWEEN.search(question)
    if match:
        return QuestionTemperatureRange(
            Decimal(match.group(1)),
            Decimal(match.group(2)),
            match.group(3).upper(),
            kind,
        )
    match = _BELOW.search(question)
    if match:
        return QuestionTemperatureRange(
            None, Decimal(match.group(1)), match.group(2).upper(), kind
        )
    match = _ABOVE.search(question)
    if match:
        return QuestionTemperatureRange(
            Decimal(match.group(1)), None, match.group(2).upper(), kind
        )
    match = _EXACT.search(question)
    if match:
        value = Decimal(match.group(1))
        return QuestionTemperatureRange(value, value, match.group(2).upper(), kind)
    return None


class TemperatureQuestionParser:
    """Parse the range represented by a binary daily-extreme question.

    Question text is immutable for the life of a market, so the actual work is a
    module-level ``lru_cache``; the runtime calls this once per live market on
    every decision cycle and the parse result never changes between calls.
    """

    def parse(self, question: str) -> QuestionTemperatureRange | None:
        return _parse_question(question)


def celsius_to_unit(value: Decimal, unit: str) -> Decimal:
    return (
        value if unit.upper() == "C" else value * Decimal(9) / Decimal(5) + Decimal(32)
    )


def _effective_buffer(
    represented: QuestionTemperatureRange,
    correction_buffer: Decimal,
    bounded_correction_buffer: Decimal | None,
) -> Decimal:
    """Widen the buffer for a two-sided "between X-Y" band.

    A between-band question resolves YES on a window only 1-2 degrees wide, and
    for an F band fed by a C sensor the conversion alone lands readings within
    half a degree of an edge. A single interim reading that rounds just past the
    upper edge is then treated as an irreversible seal even though the official
    hourly report still sits inside the band -- Seattle 2026-09-02, where the
    five-minute stream touched 69.8F (rounds to 70) on a 68-69 band while the
    hourly METAR read 69. Demand a full extra degree of clearance so ordinary
    conversion/rounding noise on one row cannot manufacture that certainty.
    """

    if (
        bounded_correction_buffer is not None
        and represented.lower is not None
        and represented.upper is not None
        and represented.lower != represented.upper
    ):
        return max(correction_buffer, bounded_correction_buffer)
    return correction_buffer


def yes_is_monotonically_impossible(
    represented: QuestionTemperatureRange,
    *,
    observed_maximum_celsius: Decimal,
    observed_minimum_celsius: Decimal,
    correction_buffer: Decimal = Decimal(1),
    bounded_correction_buffer: Decimal | None = Decimal(1),
) -> bool:
    """Use the monotonic daily extreme, with a correction/conversion buffer."""
    buffer = _effective_buffer(
        represented, correction_buffer, bounded_correction_buffer
    )
    if represented.kind == "maximum" and represented.upper is not None:
        observed = celsius_to_unit(observed_maximum_celsius, represented.unit)
        return observed > represented.upper + buffer
    if represented.kind == "minimum" and represented.lower is not None:
        observed = celsius_to_unit(observed_minimum_celsius, represented.unit)
        return observed < represented.lower - buffer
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
