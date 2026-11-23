"""Settlement rule of the METAR-based daily temperature markets.

From ~Nov 2026 Polymarket settles each daily high/low market on the routine
METAR reports published by the Aviation Weather Center:

* the qualifying temperature is the T-group remark (tenths of a degree C);
  without it, the whole-degree body group (``18/12``, ``M11/M17``) governs;
* SPECI reports never count; every other report is routine, labelled or not;
* a report counts when its time stamp falls on the local observation date;
* the value is converted to the market unit (F = C*9/5+32) and rounded to the
  nearest whole degree with an exact half rounded UP (``-8.5 -> -8``).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

_TIME_GROUP = re.compile(r"\b(\d{2})(\d{2})(\d{2})Z\b")
# The dew point may be missing: ``T0050`` (temperature only) in the remark,
# and ``05/`` (US) or ``M05///`` (ICAO) in the body. A report counts unless it
# has no temperature in either place (2026-11-23 review: ``M05///`` dropped a
# routine report the contract counts).
_T_GROUP = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")
_BODY_TEMP = re.compile(r"(?:^|\s)(M?\d{2})/(?:M?\d{2}|//)?(?=\s|$)")


@dataclass(frozen=True)
class MetarReport:
    observed_at: datetime
    routine: bool
    temperature_c: Decimal | None


def round_half_up(value: Decimal) -> int:
    """Nearest whole degree, exact half toward +infinity (``-8.5 -> -8``)."""

    return math.floor(value + Decimal("0.5"))


def to_market_value(celsius: Decimal, unit: str) -> int:
    if unit.upper() == "F":
        return round_half_up(celsius * Decimal(9) / Decimal(5) + Decimal(32))
    return round_half_up(celsius)


def _observed_at(day: int, hour: int, minute: int, reference: datetime) -> datetime:
    """Resolve a ``ddhhmmZ`` group to the datetime closest to ``reference``."""

    reference = reference.astimezone(UTC)
    candidates: list[datetime] = []
    for month_shift in (-1, 0, 1):
        year = reference.year + (reference.month - 1 + month_shift) // 12
        month = (reference.month - 1 + month_shift) % 12 + 1
        try:
            candidates.append(datetime(year, month, day, hour, minute, tzinfo=UTC))
        except ValueError:
            continue
    return min(candidates, key=lambda value: abs(value - reference))


def parse_metar(raw: str, *, reference: datetime) -> MetarReport | None:
    """Parse one raw report line; ``None`` when it carries no time group."""

    text = raw.strip()
    if not text:
        return None
    routine = not text.upper().startswith("SPECI")
    time_match = _TIME_GROUP.search(text)
    if time_match is None:
        return None
    observed_at = _observed_at(
        int(time_match.group(1)), int(time_match.group(2)), int(time_match.group(3)), reference
    )
    temperature: Decimal | None = None
    remarks = text.split(" RMK ", 1)[1] if " RMK " in text else ""
    remark = _T_GROUP.search(remarks)
    if remark is not None:
        sign = Decimal(-1) if remark.group(1) == "1" else Decimal(1)
        temperature = sign * Decimal(remark.group(2)) / Decimal(10)
    else:
        body = text.split(" RMK ", 1)[0]
        group = _BODY_TEMP.search(body)
        if group is not None:
            token = group.group(1)
            temperature = (
                -Decimal(token[1:]) if token.startswith("M") else Decimal(token)
            )
    return MetarReport(observed_at=observed_at, routine=routine, temperature_c=temperature)


def local_window(timezone: str, local_date: date) -> tuple[datetime, datetime]:
    """UTC bounds ``[start, end)`` of a local calendar date, DST-aware."""

    zone = ZoneInfo(timezone)
    start = datetime(local_date.year, local_date.month, local_date.day, tzinfo=zone)
    end = start + timedelta(days=1)
    # Re-anchor the end on the next local midnight (a DST day is 23/25 hours).
    end = datetime(end.year, end.month, end.day, tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def qualifying_reports(
    reports: Iterable[MetarReport], timezone: str, local_date: date
) -> list[MetarReport]:
    """Routine reports with a temperature on the local date, oldest first."""

    start, end = local_window(timezone, local_date)
    unique: dict[datetime, MetarReport] = {}
    for report in reports:
        if (
            report.routine
            and report.temperature_c is not None
            and start <= report.observed_at < end
        ):
            # The source shows one report per time stamp (a COR replaces it);
            # callers pass reports newest-last, so the last one wins.
            unique[report.observed_at] = report
    return [unique[key] for key in sorted(unique)]


def daily_extreme(
    reports: Iterable[MetarReport],
    timezone: str,
    local_date: date,
    kind: str,
    unit: str,
) -> int | None:
    values = [
        to_market_value(report.temperature_c, unit)
        for report in qualifying_reports(reports, timezone, local_date)
        if report.temperature_c is not None
    ]
    if not values:
        return None
    return max(values) if kind == "maximum" else min(values)


def routine_metar_temperature(raw_report: str | None, report_type: str | None) -> Decimal | None:
    """Contract temperature of one live report, or ``None`` when it cannot count.

    A report counts only when it is explicitly routine: the feed's own type is
    not SPECI and the text does not start with SPECI. A missing raw text, or a
    report with no temperature in the remark or the body, is disregarded.
    """

    if not raw_report or (report_type or "").strip().upper() == "SPECI":
        return None
    report = parse_metar(raw_report, reference=datetime.now(UTC))
    if report is None or not report.routine:
        return None
    return report.temperature_c
