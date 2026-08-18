from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class TemperatureRange:
    lower: Decimal | None
    upper: Decimal | None
    lower_inclusive: bool = True
    upper_inclusive: bool = True

    def contains(self, temperature: Decimal) -> bool:
        if self.lower is not None and (
            temperature < self.lower
            or (temperature == self.lower and not self.lower_inclusive)
        ):
            return False
        return self.upper is None or not (
            temperature > self.upper
            or (temperature == self.upper and not self.upper_inclusive)
        )


class OutcomeParseError(ValueError):
    pass


class TemperatureOutcomeParser:
    _exact = re.compile(r"^(\d+(?:\.\d+)?)\s*°?\s*([CF])$", re.IGNORECASE)
    _range = re.compile(
        r"^(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)\s*°?\s*([CF])$", re.IGNORECASE
    )
    _below = re.compile(r"^(\d+(?:\.\d+)?)\s*°?\s*([CF])\s+or below$", re.IGNORECASE)
    _above = re.compile(r"^(\d+(?:\.\d+)?)\s*°?\s*([CF])\s+or higher$", re.IGNORECASE)

    def parse(self, label: str, expected_unit: str) -> TemperatureRange:
        text = label.strip()
        match = self._exact.fullmatch(text)
        if match:
            self._unit(match.group(2), expected_unit)
            value = Decimal(match.group(1))
            return TemperatureRange(value, value)
        match = self._range.fullmatch(text)
        if match:
            self._unit(match.group(3), expected_unit)
            return TemperatureRange(Decimal(match.group(1)), Decimal(match.group(2)))
        match = self._below.fullmatch(text)
        if match:
            self._unit(match.group(2), expected_unit)
            return TemperatureRange(None, Decimal(match.group(1)))
        match = self._above.fullmatch(text)
        if match:
            self._unit(match.group(2), expected_unit)
            return TemperatureRange(Decimal(match.group(1)), None)
        raise OutcomeParseError(f"Unsupported temperature outcome: {label!r}")

    @staticmethod
    def _unit(outcome_unit: str, expected_unit: str) -> None:
        if outcome_unit.upper() != expected_unit.upper():
            raise OutcomeParseError(
                "Outcome unit differs from the resolution specification"
            )
