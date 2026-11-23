from __future__ import annotations

import re
from decimal import Decimal

# METAR carries the temperature twice: the mandatory whole-degree group, and,
# at stations that report it, the RMK ``Tsnnnsnnn`` group in tenths. Resolution
# buckets are one degree wide, so the tenths decide bucket membership near a
# boundary and must win whenever both are present.
# Missing dew point: ``T0050``, ``05/`` and ``M05///`` all still carry the
# temperature (same rule as metar_settlement).
_PRECISE_TEMPERATURE = re.compile(r"(?:^|\s)T([01])(\d{3})(?:[01]\d{3})?(?:\s|$)")
_WHOLE_TEMPERATURE = re.compile(r"(?:^|\s)(M?\d{2})/(?:M?\d{2}|//)?(?:\s|$)")


def decode_temperature_celsius(raw_report: str) -> Decimal | None:
    """Decode the auditable temperature from raw METAR text.

    Shared by every METAR-derived provider, so a vendor's own decoded value can
    never become resolution evidence and two providers quoting the same report
    can never disagree about what that report said.
    """

    precise = _PRECISE_TEMPERATURE.search(raw_report)
    if precise is not None:
        magnitude = Decimal(precise.group(2)) / Decimal(10)
        return -magnitude if precise.group(1) == "1" else magnitude
    whole = _WHOLE_TEMPERATURE.search(raw_report)
    if whole is None:
        return None
    token = whole.group(1)
    return Decimal(-int(token[1:]) if token.startswith("M") else int(token))
