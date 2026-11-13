from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from weather_trader.backtesting.sealed import (
    MarketBin,
    TradePrint,
    near_trigger,
    seal_trigger,
    settle_pnl,
    simulate_fills,
    taker_fee,
)

TZ = "America/New_York"
DAY_END = datetime(2026, 11, 13, 5, tzinfo=UTC)


def _at(hour: int, minute: int = 51) -> datetime:
    return datetime(2026, 11, 12, hour, minute, tzinfo=UTC)


def test_a_maximum_above_a_bin_seals_its_no_at_that_report() -> None:
    values = [(_at(14), 58), (_at(17), 62), (_at(19), 63)]
    trigger = seal_trigger(values, MarketBin(60, 61, "maximum", "F"), DAY_END)
    assert trigger is not None
    assert (trigger.at, trigger.outcome, trigger.kind) == (_at(17), "No", "intraday_seal")


def test_an_open_top_bin_reached_seals_its_yes() -> None:
    values = [(_at(14), 58), (_at(18), 68)]
    trigger = seal_trigger(values, MarketBin(68, None, "maximum", "F"), DAY_END)
    assert trigger is not None
    assert (trigger.at, trigger.outcome) == (_at(18), "Yes")


def test_a_band_still_open_seals_only_at_day_end() -> None:
    values = [(_at(14), 58), (_at(18), 60)]
    trigger = seal_trigger(values, MarketBin(60, 61, "maximum", "F"), DAY_END)
    assert trigger is not None
    assert (trigger.at, trigger.outcome, trigger.kind) == (DAY_END, "Yes", "end_of_day_seal")


def test_a_minimum_below_a_bin_seals_its_no() -> None:
    values = [(_at(6), 10), (_at(9), 7)]
    trigger = seal_trigger(values, MarketBin(8, 9, "minimum", "C"), DAY_END)
    assert trigger is not None
    assert (trigger.at, trigger.outcome) == (_at(9), "No")


def test_near_waits_for_the_local_hour_and_the_distance() -> None:
    # 19:51Z is 14:51 in New York; 17:51Z is 12:51.
    values = [(_at(17), 55), (_at(19), 57)]
    bin_ = MarketBin(60, 61, "maximum", "F")
    assert near_trigger(values, bin_, TZ, min_local_hour=14, distance=4) is None
    trigger = near_trigger(values, bin_, TZ, min_local_hour=14, distance=3)
    assert trigger is not None
    assert (trigger.at, trigger.outcome, trigger.kind) == (_at(19), "No", "near")


def test_near_ignores_bins_already_passed() -> None:
    values = [(_at(19), 66)]
    assert near_trigger(values, MarketBin(60, 61, "maximum", "F"), TZ, min_local_hour=14, distance=1) is None


def _print(minutes_after: int, side: str, price: str, size: str, token: str = "win") -> TradePrint:
    return TradePrint(
        timestamp=_at(17) + timedelta(minutes=minutes_after),
        token_id=token,
        side=side,
        price=Decimal(price),
        size=Decimal(size),
    )


def test_fills_respect_latency_price_side_token_and_budget() -> None:
    prints = [
        _print(1, "BUY", "0.90", "100"),  # before we could react: competitor
        _print(5, "BUY", "0.995", "100"),  # above our price cap
        _print(6, "SELL", "0.90", "100"),  # maker liquidity, not taker
        _print(7, "BUY", "0.90", "100", token="lose"),  # other token
        _print(8, "BUY", "0.95", "10"),
        _print(9, "BUY", "0.96", "1000"),
    ]
    fill = simulate_fills(
        prints,
        token_id="win",
        available_at=_at(17) + timedelta(minutes=3),
        trigger_at=_at(17),
        until=DAY_END,
        max_price=Decimal("0.97"),
        budget=Decimal(20),
        capture=Decimal("0.5"),
        mode="taker",
    )
    assert fill.competitor_shares_before == Decimal(100)
    first_cost = Decimal(5) * (Decimal("0.95") + taker_fee(Decimal("0.95")))
    second_shares = (Decimal(20) - first_cost) / (Decimal("0.96") + taker_fee(Decimal("0.96")))
    assert fill.shares == Decimal(5) + second_shares
    assert fill.cost + fill.fees == Decimal(20)


def test_maker_mode_takes_sell_prints_without_fee() -> None:
    fill = simulate_fills(
        [_print(5, "SELL", "0.80", "10")],
        token_id="win",
        available_at=_at(17),
        trigger_at=_at(17),
        until=DAY_END,
        max_price=Decimal("0.97"),
        budget=Decimal(100),
        capture=Decimal(1),
        mode="maker",
    )
    assert (fill.shares, fill.cost, fill.fees) == (Decimal(10), Decimal("8.00"), Decimal(0))
    assert settle_pnl(fill, bought="No", winner="No") == Decimal("2.00")
    assert settle_pnl(fill, bought="No", winner="Yes") == Decimal("-8.00")
