"""Distribution lane: buy probable bins cheaply, sell on convergence, cut losers."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from weather_trader.market_data import LocalOrderBook
from weather_trader.paper import StationExtrema
from weather_trader.paper.distribution import (
    BinMarket,
    DistLedger,
    DistributionLane,
    bin_probability,
    register_station_zone,
)
from weather_trader.signals.temperature_market import QuestionTemperatureRange
from weather_trader.weather import EnsembleExtremeForecast

DAY = date(2026, 9, 16)


def _forecast(maxima: list[int], station: str = "RPLL") -> EnsembleExtremeForecast:
    return EnsembleExtremeForecast(
        station_id=station, local_date=DAY, generated_at=datetime(2026, 9, 15, 12, tzinfo=UTC),
        member_maxima_celsius=tuple(Decimal(m) for m in maxima),
        member_minima_celsius=tuple(Decimal(24) for _ in maxima), model_count=4, bias_celsius=Decimal(0),
    )


def _bin(token: str, lower: int, upper: int | None = None, kind: str = "maximum") -> BinMarket:
    upper = lower if upper is None else upper
    return BinMarket(
        market_id=f"m{token}", condition_id=f"0xc{token}", token_id=token,
        title=f"Will the highest temperature in Manila be {lower}°C on September 16?", city="Manila",
        station_id="RPLL", timezone="Asia/Manila", local_date=DAY,
        represented=QuestionTemperatureRange(lower=Decimal(lower), upper=Decimal(upper), unit="C", kind=kind),
    )


def _book(token: str, bid: str | None, ask: str | None, size: str = "500") -> LocalOrderBook:
    book = LocalOrderBook(token)
    book.apply({"event_type": "book", "asset_id": token,
                "bids": [{"price": bid, "size": size}] if bid else [],
                "asks": [{"price": ask, "size": size}] if ask else [],
                "hash": f"{token}-{bid}-{ask}", "timestamp": int(datetime.now(UTC).timestamp() * 1000)})
    return book


def _lane(books: dict[str, LocalOrderBook], **overrides) -> DistributionLane:
    async def get_books(ids):
        return {i: books[i] for i in ids if i in books}

    params = {
        "budget": Decimal(300), "event_budget": Decimal(30), "max_position_notional": Decimal(20), "min_notional": Decimal(2),
        "max_bins_per_event": 3, "min_probability": Decimal("0.20"), "max_entry_price": Decimal("0.70"),
        "min_expected_return": Decimal("0.30"), "take_profit_bid": Decimal("0.90"), "overpriced_margin": Decimal("0.15"),
        "cut_probability": Decimal("0.10"), "books": get_books,
    }
    params.update(overrides)
    return DistributionLane(**params)


def test_bin_probability_counts_members_and_is_sharpened_by_the_running_extreme() -> None:
    # 100 members at 30, 60 at 31, 22 at 32 -> P(31) = 0.33
    fc = _forecast([30] * 100 + [31] * 60 + [32] * 22)
    rep31 = QuestionTemperatureRange(lower=Decimal(31), upper=Decimal(31), unit="C", kind="maximum")
    assert abs(bin_probability(fc, rep31, None) - Decimal(60) / Decimal(182)) < Decimal("0.001")
    # Today: the running maximum is already 32 -> "exactly 31" is dead.
    hot = StationExtrema("RPLL", DAY, Decimal(32), Decimal(24), datetime(2026, 9, 16, 6, tzinfo=UTC))
    assert bin_probability(fc, rep31, hot) == Decimal(0)
    # "31 or lower" with a running max of 32 is likewise impossible; "32 or higher" is certain.
    rep_low = QuestionTemperatureRange(lower=None, upper=Decimal(31), unit="C", kind="maximum")
    rep_high = QuestionTemperatureRange(lower=Decimal(32), upper=None, unit="C", kind="maximum")
    assert bin_probability(fc, rep_low, hot) == Decimal(0)
    assert bin_probability(fc, rep_high, hot) == Decimal(1)
    assert bin_probability(None, rep31, None) is None


async def test_lane_buys_the_top_cheap_bins_of_an_event_sized_by_probability() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)  # 20:00 in Manila, the evening before
    fc = _forecast([30] * 100 + [31] * 60 + [32] * 22)
    bins = [_bin("t29", 29), _bin("t30", 30), _bin("t31", 31), _bin("t32", 32)]
    books = {"t29": _book("t29", "0.03", "0.05"), "t30": _book("t30", "0.30", "0.34"),
             "t31": _book("t31", "0.15", "0.18"), "t32": _book("t32", "0.08", "0.10")}
    lane = _lane(books)
    stats = await lane.cycle(now, bins, lambda st, d: fc, lambda st, tz, d: None)

    # 29C has p=0 (not a candidate); 32C has p=0.12 < 0.20 (not a candidate);
    # 30C (p=0.55 at 0.34 -> +62%) and 31C (p=0.33 at 0.18 -> +83%) are bought.
    assert stats["entered"] == 2
    assert set(lane.ledger.positions) == {"t30", "t31"}
    p30, p31 = lane.ledger.positions["t30"], lane.ledger.positions["t31"]
    # $30 event budget split 0.55:0.33, capped at $20 per position.
    assert Decimal(18) < p30.shares * p30.avg_price <= Decimal("20.2")
    assert Decimal(10) < p31.shares * p31.avg_price < Decimal("12.5")
    assert lane.ledger.cash < Decimal(300)
    assert str(bins[0].event_key) in lane.ledger.entered_events
    # The event is not re-entered on the next cycle.
    stats = await lane.cycle(now + timedelta(minutes=1), bins, lambda st, d: fc, lambda st, tz, d: None)
    assert stats["entered"] == 0


async def test_lane_refuses_expensive_or_low_return_bins() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    fc = _forecast([30] * 150 + [31] * 32)  # P(30)=0.82, P(31)=0.18
    bins = [_bin("t30", 30), _bin("t31", 31)]
    # 30C priced at 0.75 (above max entry) -> skipped; 31C below min probability.
    lane = _lane({"t30": _book("t30", "0.72", "0.75"), "t31": _book("t31", "0.15", "0.18")})
    stats = await lane.cycle(now, bins, lambda st, d: fc, lambda st, tz, d: None)
    assert stats["entered"] == 0 and lane.ledger.skipped_price == 1
    # 30C at 0.68: p/ask - 1 = 0.21 < 0.30 -> not enough expected return.
    lane = _lane({"t30": _book("t30", "0.65", "0.68")})
    stats = await lane.cycle(now, bins[:1], lambda st, d: fc, lambda st, tz, d: None)
    assert stats["entered"] == 0 and lane.ledger.skipped_return == 1


async def test_lane_takes_profit_cuts_dying_bins_and_sells_overpriced_ones() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    fc = _forecast([30] * 100 + [31] * 60 + [32] * 22)
    bins = [_bin("t30", 30), _bin("t31", 31)]
    books = {"t30": _book("t30", "0.30", "0.34"), "t31": _book("t31", "0.15", "0.18")}
    lane = _lane(books)
    await lane.cycle(now, bins, lambda st, d: fc, lambda st, tz, d: None)
    assert set(lane.ledger.positions) == {"t30", "t31"}

    # Next day, the running max reaches 31 with the afternoon still open:
    # 30C is now impossible (cut), 31C converges and the bid reaches 0.92 (take profit).
    later = datetime(2026, 9, 16, 5, tzinfo=UTC)
    books["t30"] = _book("t30", "0.04", "0.06")
    books["t31"] = _book("t31", "0.92", "0.95")
    running = StationExtrema("RPLL", DAY, Decimal(31), Decimal(25), later)
    stats = await lane.cycle(later, bins, lambda st, d: fc, lambda st, tz, d: running)
    assert stats["exited"] == 2
    reasons = {t.token_id: t.reason for t in lane.ledger.trades if t.pnl is not None}
    assert reasons == {"t30": "cut_dying_bin", "t31": "take_profit"}
    pnl = {t.token_id: t.pnl for t in lane.ledger.trades if t.pnl is not None}
    assert pnl["t30"] < 0 and pnl["t31"] > 0
    assert pnl["t31"] > -pnl["t30"]  # the winner pays for the loser
    assert not lane.ledger.positions

    # Overpriced: model says 0.33 but the bid is 0.55 (> p + 0.15 and above entry).
    lane = _lane({"t31": _book("t31", "0.15", "0.18")})
    await lane.cycle(now, [bins[1]], lambda st, d: fc, lambda st, tz, d: None)
    lane._books = (lambda ids: _async({"t31": _book("t31", "0.55", "0.58")}))  # type: ignore[assignment]
    stats = await lane.cycle(now + timedelta(hours=3), [bins[1]], lambda st, d: fc, lambda st, tz, d: None)
    assert stats["exited"] == 1
    assert lane.ledger.trades[-1].reason == "overpriced_vs_model"


async def _async(value):
    return value


def test_ledger_round_trips_through_its_checkpoint() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    ledger = DistLedger(budget=Decimal(300), cash=Decimal(270))
    ledger.started_at = now
    ledger.entered_events["('RPLL', datetime.date(2026, 9, 16), 'maximum')"] = now.isoformat()
    from weather_trader.paper.distribution import DistPosition, DistTrade
    ledger.positions["t30"] = DistPosition(
        token_id="t30", market_id="m", condition_id="0xc", title="t", city="Manila", station_id="RPLL",
        local_date=DAY, kind="maximum", shares=Decimal("55.5"), cost=Decimal("19.2"), avg_price=Decimal("0.346"),
        probability_at_entry=Decimal("0.55"), opened_at=now, last_probability=Decimal("0.55"),
    )
    ledger.trades.append(DistTrade(token_id="t30", title="t", city="Manila", side="BUY", shares=Decimal("55.5"),
                                   price=Decimal("0.34"), pnl=None, probability=Decimal("0.55"), at=now,
                                   reason="distribution_entry"))
    restored = DistLedger.restore(ledger.snapshot(), Decimal(300))
    assert restored.cash == Decimal(270)
    assert restored.positions["t30"].local_date == DAY
    assert restored.trades[0].pnl is None
    assert restored.entered_events == ledger.entered_events
    register_station_zone("RPLL", "Asia/Manila")


def test_station_bias_shifts_tomorrows_members_but_not_todays() -> None:
    """KMIA runs ~2C above the grid: with the learned shift, 'exactly 31' is
    what the raw 29 members become. The running day already carries the live
    bias from the provider, so the shift is not applied when extrema exist."""

    fc = _forecast([29] * 182)
    rep31 = QuestionTemperatureRange(lower=Decimal(31), upper=Decimal(31), unit="C", kind="maximum")
    assert bin_probability(fc, rep31, None) == Decimal(0)
    assert bin_probability(fc, rep31, None, (Decimal(2), Decimal(0))) == Decimal(1)
    today = StationExtrema("RPLL", DAY, Decimal(27), Decimal(24), datetime(2026, 9, 16, 3, tzinfo=UTC))
    assert bin_probability(fc, rep31, today, (Decimal(2), Decimal(0))) == Decimal(0)


async def test_lane_refuses_a_bin_the_market_prices_ten_times_cheaper_than_we_do() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    fc = _forecast([30] * 100 + [31] * 82)  # P(30) = 0.55
    lane = _lane({"t30": _book("t30", "0.03", "0.05")})  # +1000% "return"
    stats = await lane.cycle(now, [_bin("t30", 30)], lambda st, d: fc, lambda st, tz, d: None)
    assert stats["entered"] == 0
    assert lane.ledger.skipped_too_good == 1
