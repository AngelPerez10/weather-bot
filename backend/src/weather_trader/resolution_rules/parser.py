from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, time
from decimal import Decimal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from weather_trader.domain.models import (
    HKO_STATION_ID,
    ResolutionSpec,
    RoundingMethod,
    StationType,
)

CITY_TIMEZONES = {
    "amsterdam": "Europe/Amsterdam",
    "ankara": "Europe/Istanbul",
    "atlanta": "America/New_York",
    "austin": "America/Chicago",
    "beijing": "Asia/Shanghai",
    "buenos aires": "America/Argentina/Buenos_Aires",
    "busan": "Asia/Seoul",
    "cape town": "Africa/Johannesburg",
    "chengdu": "Asia/Shanghai",
    "chongqing": "Asia/Shanghai",
    "hong kong": "Asia/Hong_Kong",
    "shanghai": "Asia/Shanghai",
    "new york": "America/New_York",
    "chicago": "America/Chicago",
    "miami": "America/New_York",
    "dallas": "America/Chicago",
    "denver": "America/Denver",
    "helsinki": "Europe/Helsinki",
    "houston": "America/Chicago",
    "istanbul": "Europe/Istanbul",
    "guangzhou": "Asia/Shanghai",
    "jinan": "Asia/Shanghai",
    "jeddah": "Asia/Riyadh",
    "karachi": "Asia/Karachi",
    "kuala lumpur": "Asia/Kuala_Lumpur",
    "london": "Europe/London",
    "los angeles": "America/Los_Angeles",
    "lucknow": "Asia/Kolkata",
    "madrid": "Europe/Madrid",
    "manila": "Asia/Manila",
    "mexico city": "America/Mexico_City",
    "milan": "Europe/Rome",
    "moscow": "Europe/Moscow",
    "munich": "Europe/Berlin",
    "new york city": "America/New_York",
    "panama city": "America/Panama",
    "paris": "Europe/Paris",
    "qingdao": "Asia/Shanghai",
    "san francisco": "America/Los_Angeles",
    "sao paulo": "America/Sao_Paulo",
    "seattle": "America/Los_Angeles",
    "seoul (incheon)": "Asia/Seoul",
    "shenzhen": "Asia/Shanghai",
    "singapore": "Asia/Singapore",
    "taipei": "Asia/Taipei",
    "tel aviv": "Asia/Jerusalem",
    "tokyo": "Asia/Tokyo",
    "toronto": "America/Toronto",
    "warsaw": "Europe/Warsaw",
    "wellington": "Pacific/Auckland",
    "wuhan": "Asia/Shanghai",
    "zhengzhou": "Asia/Shanghai",
}


def _utc_today() -> date:
    return datetime.now(UTC).date()


class ResolutionRulesParser:
    """A deterministic, fail-closed parser. LLM extraction may be added only upstream."""

    _city = re.compile(
        r"(?:highest|lowest|maximum|minimum) temperature (?:in|at) "
        r"([A-Za-z .()'-]+?)(?:\s+be|\s+on|\s+for|\?|$)",
        re.IGNORECASE,
    )
    _date = re.compile(
        r"\b(?:on|for)\s+([A-Z][a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(20\d{2}))?",
        re.IGNORECASE,
    )
    _icao = re.compile(r"\b([A-Z]{4})\b")
    _site_parameter = re.compile(r"[?&]site=([A-Za-z]{4})\b")
    # "This market will resolve off of the Hourly Data provided using the
    # 'Show Hourly Data' button." The resolution page publishes a reading every
    # five minutes for a modern ASOS station, and those interim rows regularly
    # sit a whole degree away from the official hourly report -- Austin
    # 2026-08-31 peaked at 100F on the five-minute stream while the hourly view
    # never left 99F. Reading the wrong rows manufactures a certainty the
    # contract never offered, so this clause has to be honoured explicitly.
    _hourly_only = re.compile(
        r"hourly\s+data|show\s+hourly", re.IGNORECASE
    )
    # Nov 2026 wording: "...reported in the hourly temperature remark of any
    # routine (METAR) observation..." with the bins stated in a separate
    # sentence ("Each market in this event states its range in whole degrees
    # Fahrenheit"). The rules quote Celsius examples (T01390133 is 13.9°C), so
    # the first unit mentioned is NOT the market's unit.
    _routine_metar = re.compile(
        r"hourly\s+temperature\s+remark\s+of\s+any\s+routine", re.IGNORECASE
    )
    _market_unit = re.compile(
        r"states\s+its\s+range\s+in\s+whole\s+degrees\s+(fahrenheit|celsius)",
        re.IGNORECASE,
    )

    # Hong Kong markets name the Observatory's own "Absolute Daily Max/Min" from
    # its Daily Extract, not an airport METAR. Finalised results from Oct 2026
    # (62 of 62 days, highest and lowest) always landed in the bin of the
    # *integer part* of the one-decimal value, i.e. FLOOR, never nearest.
    _hko_rules = re.compile(
        r"hong\s+kong\s+observatory.{0,200}absolute\s+daily\s+(?:max|min)",
        re.IGNORECASE | re.DOTALL,
    )

    def __init__(self, allowed_source_hosts: Iterable[str] = ()) -> None:
        self._allowed_source_hosts = frozenset(
            host.lower() for host in allowed_source_hosts
        )

    def parse(
        self,
        *,
        market_id: str,
        question: str,
        rules: str,
        resolution_source: str | None,
        primary_source_accessible: bool = False,
    ) -> ResolutionSpec:
        normalized = " ".join(rules.split())
        source = resolution_source or self._source_from_rules(rules)
        city = self._extract_city(question)
        local_date = self._extract_date(question)
        station_name, station_id, station_type = self._extract_station(normalized)
        hko = bool(self._hko_rules.search(normalized)) and "weather.gov.hk" in (
            (source or "").lower() or normalized.lower()
        )
        if hko:
            station_name, station_id, station_type = (
                "Hong Kong Observatory",
                HKO_STATION_ID,
                StationType.OTHER,
            )
        timezone = CITY_TIMEZONES.get((city or "").lower())
        routine_metar_only = bool(self._routine_metar.search(normalized))
        if routine_metar_only:
            unit, rounding = self._routine_metar_unit_and_rounding(normalized)
        elif hko:
            unit, rounding = self._unit(normalized), RoundingMethod.FLOOR
        else:
            unit = self._unit(normalized)
            rounding = self._rounding(normalized)
        ambiguities: list[str] = []
        if not source:
            ambiguities.append("resolution_source_missing")
        elif (
            self._allowed_source_hosts
            and (urlparse(source).hostname or "").lower()
            not in self._allowed_source_hosts
        ):
            ambiguities.append("resolution_source_host_not_allowed")
        elif not primary_source_accessible:
            # Discovery is intentionally offline with respect to resolution pages. A later
            # provider-health check must attest that the exact source was reachable.
            ambiguities.append("primary_source_unverified")
        if not station_id:
            ambiguities.append("station_id_unknown")
        if not timezone:
            ambiguities.append("timezone_ambiguous")
        if not local_date:
            ambiguities.append("local_date_unknown")
        if unit is None:
            ambiguities.append("temperature_unit_unknown")
        if rounding is RoundingMethod.UNKNOWN:
            ambiguities.append("rounding_method_unknown")
        if not city:
            ambiguities.append("city_unknown")

        start, end = self._observation_window(local_date, timezone)
        confidence = Decimal("1.00") if not ambiguities else Decimal("0.00")
        official_daily_report_required = (
            "daily extract" in normalized.lower()
            or "daily observations" in normalized.lower()
        )
        hourly_data_only = bool(self._hourly_only.search(normalized))
        # Both clauses present means the rules name two different row sets --
        # the official daily extract and the hourly view -- which can round to
        # opposite sides of a band edge. Keep trading the market (the hourly
        # view governs per the Austin 2026-08-31 precedent) but flag it so the
        # engine demands a contractual, hourly-filtered seal and extra clearance.
        resolution_basis_conflict = (
            official_daily_report_required and hourly_data_only
        )
        rules_hash = hashlib.sha256(rules.encode("utf-8")).hexdigest()
        return ResolutionSpec(
            market_id=market_id,
            city=city,
            station_name=station_name,
            station_id=station_id,
            station_type=station_type,
            resolution_source=source,
            timezone=timezone,
            local_date=local_date,
            unit=unit,
            rounding_method=rounding,
            observation_window_start=start,
            observation_window_end=end,
            official_daily_report_required=official_daily_report_required,
            hourly_data_only=hourly_data_only,
            resolution_basis_conflict=resolution_basis_conflict,
            routine_metar_only=routine_metar_only,
            confidence=confidence,
            ambiguities=tuple(ambiguities),
            trade_allowed=confidence >= Decimal("0.98"),
            original_rules=rules,
            rules_hash=rules_hash,
        )

    def _extract_city(self, question: str) -> str | None:
        match = self._city.search(question)
        return match.group(1).strip() if match else None

    def _extract_date(self, question: str) -> date | None:
        match = self._date.search(question)
        if not match:
            return None
        month, day, year = match.groups()
        if year:
            try:
                return datetime.strptime(f"{month} {day} {year}", "%B %d %Y").date()
            except ValueError:
                return None
        # Questions carry no year ("on November 24?"). Daily markets are listed
        # a day or two ahead and settle a day or two after, so the right year
        # is the one that puts the date nearest to today: on Dec 31 "January 1"
        # is next year, on Jan 1 "December 31" is last year (2026-11-23 review;
        # the current year alone read both wrong).
        today = _utc_today()
        candidates = []
        for offset in (-1, 0, 1):
            try:
                candidates.append(
                    datetime.strptime(
                        f"{month} {day} {today.year + offset}", "%B %d %Y"
                    ).date()
                )
            except ValueError:
                continue  # February 29 outside a leap year
        if not candidates:
            return None
        return min(candidates, key=lambda value: abs((value - today).days))

    def _extract_station(
        self, rules: str
    ) -> tuple[str | None, str | None, StationType]:
        # The ``site=`` query parameter is the authoritative station in NOAA
        # timeseries rules and is not always uppercase (``?site=rcss``). Read it
        # case-insensitively first; a bare four-letter scan cannot do the same
        # without matching ordinary lowercase words in the prose.
        site = self._site_parameter.search(rules)
        if site:
            return None, site.group(1).upper(), StationType.ICAO
        # Rules often mention the provider before the actual station, for
        # example ``NOAA ... ?site=LLBG``. Looking at only the first four-letter
        # token discarded the real ICAO code for every such market.
        reserved = {"NOAA", "METAR", "WMOA"}
        icao = next(
            (
                candidate
                for candidate in self._icao.findall(rules)
                if candidate not in reserved
            ),
            None,
        )
        if icao:
            return None, icao, StationType.ICAO
        airport = re.search(
            r"(?:at the |the )?([A-Za-z .'-]+ Airport Station)", rules, re.IGNORECASE
        )
        return (
            (airport.group(1), None, StationType.UNKNOWN)
            if airport
            else (None, None, StationType.UNKNOWN)
        )

    def source_from_rules(self, rules: str) -> str | None:
        """The resolution URL embedded in the rules text, if the field is absent.

        Public because callers deciding whether a source was health-checked must
        resolve the same URL this parser would use.
        """

        url = re.search(r"https?://[^\s)]+", rules)
        return url.group(0).rstrip(".,") if url else None

    def _source_from_rules(self, rules: str) -> str | None:
        return self.source_from_rules(rules)

    def _unit(self, rules: str) -> str | None:
        lower = rules.lower()
        if "degrees celsius" in lower or "°c" in lower:
            return "C"
        if "degrees fahrenheit" in lower or "°f" in lower:
            return "F"
        return None

    def _routine_metar_unit_and_rounding(
        self, rules: str
    ) -> tuple[str | None, RoundingMethod]:
        """Unit and rounding of the METAR-remark wording, or unknown (fail closed)."""

        match = self._market_unit.search(rules)
        unit = None if match is None else ("F" if match.group(1).lower() == "fahrenheit" else "C")
        rounding = (
            RoundingMethod.NEAREST_INTEGER
            if "rounded to the nearest whole degree" in rules.lower()
            and "exactly half rounded up" in rules.lower()
            else RoundingMethod.UNKNOWN
        )
        return unit, rounding

    def _rounding(self, rules: str) -> RoundingMethod:
        lower = rules.lower()
        if "whole degrees" in lower or "whole degree" in lower:
            return RoundingMethod.REPORTED_INTEGER
        if "rounded to the nearest" in lower:
            return RoundingMethod.NEAREST_INTEGER
        if "rounded down" in lower or "floor" in lower:
            return RoundingMethod.FLOOR
        if "rounded up" in lower or "ceiling" in lower:
            return RoundingMethod.CEILING
        return RoundingMethod.UNKNOWN

    def _observation_window(
        self, local_date: date | None, timezone: str | None
    ) -> tuple[datetime | None, datetime | None]:
        if not local_date or not timezone:
            return None, None
        tz = ZoneInfo(timezone)
        start = datetime.combine(local_date, time.min, tz)
        end = datetime.combine(local_date, time.max, tz)
        return start, end
