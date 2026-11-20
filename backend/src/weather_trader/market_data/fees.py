from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

LEGACY_WEATHER_TAKER_RATE = Decimal("0.05")
WEATHER_FEE_CHANGE_AT = datetime(2026, 11, 20, 23, 59, tzinfo=UTC)


def weather_taker_rate_at(at: datetime) -> Decimal:
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return Decimal("0.01") if at >= WEATHER_FEE_CHANGE_AT else LEGACY_WEATHER_TAKER_RATE


def parse_taker_fee_rate(market: Mapping[str, object]) -> Decimal | None:
    if market.get("feesEnabled") is False:
        return Decimal(0)
    schedule = market.get("feeSchedule")
    if not isinstance(schedule, dict) or schedule.get("exponent") != 1:
        return None
    try:
        rate = Decimal(str(schedule.get("rate")))
    except (InvalidOperation, ValueError):
        return None
    return rate if rate.is_finite() and 0 <= rate <= 1 else None


def taker_fee_per_share(price: Decimal, rate: Decimal) -> Decimal:
    return rate * price * (Decimal(1) - price)
