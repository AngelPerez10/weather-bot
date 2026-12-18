"""Per-lane drawdown stop-loss for a forecast (probabilistic) position.

A monotonic-confirmed entry is a sealed fact, so its price stop-loss sits at a
deep absolute floor (paper_stop_loss_price) and disables itself while the
station reading still supports the outcome. A probabilistic entry can simply be
a wrong forecast, so it is bounded instead as a drawdown from the fill: exit
once the best bid falls paper_probabilistic_entry_max_drawdown below average
entry. This never rises above a winning mark, so it only ever cuts a real loss.
"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import _candidate

from weather_trader.config import Settings
from weather_trader.paper import PaperPosition, PaperTradingEngine


def _engine(**overrides) -> PaperTradingEngine:
    base = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_stop_loss_enabled": True,
        "paper_stop_loss_price": Decimal("0.05"),
        "paper_stop_loss_confirmation_seconds": 10,
        "paper_exit_confirmation_seconds": 3,
        "paper_probabilistic_entry_max_drawdown": Decimal("0.12"),
    }
    base.update(overrides)
    return PaperTradingEngine(Settings(**base))


def _seed(engine, opened_at, *, tier="none", sources=()):
    engine.positions["market-1"] = PaperPosition(
        position_id="p1",
        market_id="market-1",
        token_id="no",
        title="Will the highest temperature in Paris be 23°C or below on August 7?",
        city="Paris",
        target_date=date(2026, 8, 7),
        outcome="No",
        opened_at=opened_at,
        shares=Decimal(20),
        average_entry=Decimal("0.90"),
        cost_basis=Decimal(18),
        mark_price=Decimal("0.88"),
        unrealized_pnl=Decimal("-0.4"),
        first_mover_tier=tier,
        confirming_sources=sources,
    )


def _cycle(engine, now, *, max_c, bid, ask):
    cand = _candidate(now, bid, ask, bid_size="50", ask_size="20")
    cand = replace(
        cand,
        extrema=replace(cand.extrema, maximum_celsius=max_c),
        primary_extrema=replace(cand.primary_extrema, maximum_celsius=max_c),
    )
    engine.market_update([cand], {cand.token_id: cand.book}, now)


def test_forecast_position_stops_out_at_the_drawdown_threshold() -> None:
    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine()
    _seed(engine, start - timedelta(minutes=5))

    # 0.90 entry, 0.12 drawdown -> stop at 0.78. Bid 0.77, outcome no longer
    # supported (max only 20C on a "23C or below = No"), held past 10s.
    _cycle(engine, start, max_c=Decimal(20), bid="0.77", ask="0.80")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.77", ask="0.80")

    assert engine.account(start + timedelta(seconds=15)).open_positions == 0
    assert engine.closed_trades[-1].reason == "stop_loss_protective_exit"


def test_forecast_position_above_the_drawdown_threshold_rides_on() -> None:
    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine()
    _seed(engine, start - timedelta(minutes=5))

    # Bid 0.82 is only 8c below entry -- inside the 12c drawdown band.
    _cycle(engine, start, max_c=Decimal(20), bid="0.82", ask="0.85")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.82", ask="0.85")

    assert engine.account(start + timedelta(seconds=15)).open_positions == 1
    assert not engine.closed_trades


def test_sealed_position_keeps_the_deep_absolute_floor() -> None:
    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine()
    _seed(engine, start - timedelta(minutes=5), tier="two_source",
          sources=("synoptic_data", "twc_currents_on_demand"))

    # Same 0.77 bid, but this position entered on a seal: the drawdown stop
    # must not apply, only the 0.05 absolute floor -- so it holds.
    _cycle(engine, start, max_c=Decimal(20), bid="0.77", ask="0.80")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.77", ask="0.80")

    assert engine.account(start + timedelta(seconds=15)).open_positions == 1
    assert not engine.closed_trades


def test_drawdown_zero_falls_back_to_the_absolute_floor() -> None:
    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine(paper_probabilistic_entry_max_drawdown=Decimal(0))
    _seed(engine, start - timedelta(minutes=5))

    _cycle(engine, start, max_c=Decimal(20), bid="0.77", ask="0.80")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.77", ask="0.80")

    assert engine.account(start + timedelta(seconds=15)).open_positions == 1
    assert not engine.closed_trades


def test_a_vanished_bid_under_an_unmoved_ask_is_an_air_pocket_not_a_stop() -> None:
    """Whipsaw guard (2026-09-14): entry 0.90, bid crashes to 0.60 but the ask
    still sits at 0.95 -- nobody is selling the outcome cheaper, liquidity
    just stepped away. Selling into that realises a loss on a bet the market
    has not repriced. A breach needs the ask under entry minus half the band."""

    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine(paper_probabilistic_entry_max_drawdown=Decimal("0.08"))
    _seed(engine, start - timedelta(minutes=5))

    _cycle(engine, start, max_c=Decimal(20), bid="0.60", ask="0.95")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.60", ask="0.95")
    assert engine.account(start + timedelta(seconds=15)).open_positions == 1
    assert not engine.closed_trades

    # The ask follows the bid down: a real repricing, the cap acts.
    _cycle(engine, start + timedelta(seconds=30), max_c=Decimal(20), bid="0.80", ask="0.84")
    _cycle(engine, start + timedelta(seconds=45), max_c=Decimal(20), bid="0.80", ask="0.84")
    assert engine.account(start + timedelta(seconds=45)).open_positions == 0
    assert engine.closed_trades[-1].reason == "stop_loss_protective_exit"


def test_stop_never_dumps_into_an_air_pocket_it_rests_at_the_floor_instead() -> None:
    """Miami 2026-09-14: the stop confirmed (both sides under the band) and
    then sold 25.76 shares into the only bid, 0.51, realising -49% on a bet
    that was winning. The cap must be a cap: with the bid far under the floor
    (entry - drawdown - slippage) the exit order is re-priced to the floor and
    rests; it fills only when a real buyer reaches it, and snaps back to 0.99
    if the breach clears first."""

    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine(
        paper_probabilistic_entry_max_drawdown=Decimal("0.08"),
        paper_stop_loss_max_slippage=Decimal("0.04"),
    )
    _seed(engine, start - timedelta(minutes=5))  # entry 0.90 -> floor 0.78

    # Both sides under the band, held past confirmation, but the only bid is 0.51.
    _cycle(engine, start, max_c=Decimal(20), bid="0.51", ask="0.84")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.51", ask="0.84")
    position = engine.positions["market-1"]
    assert not engine.closed_trades
    assert position.exit_order_price == Decimal("0.78")
    assert position.exit_status == "stop_resting_at_floor"

    # A real buyer at 0.80 with depth: the resting stop fills there, loss ~-11%.
    _cycle(engine, start + timedelta(seconds=30), max_c=Decimal(20), bid="0.80", ask="0.84")
    assert engine.account(start + timedelta(seconds=30)).open_positions == 0
    trade = engine.closed_trades[-1]
    assert trade.reason in {"stop_loss_limit_exit", "stop_loss_protective_exit"}
    assert trade.exit_price == Decimal("0.80")  # bounded: never the 0.51 bid


def test_a_floored_stop_snaps_back_to_099_when_the_breach_clears() -> None:
    start = datetime(2026, 8, 7, 18, tzinfo=UTC)
    engine = _engine(
        paper_probabilistic_entry_max_drawdown=Decimal("0.08"),
        paper_stop_loss_max_slippage=Decimal("0.04"),
    )
    _seed(engine, start - timedelta(minutes=5))
    _cycle(engine, start, max_c=Decimal(20), bid="0.51", ask="0.84")
    _cycle(engine, start + timedelta(seconds=15), max_c=Decimal(20), bid="0.51", ask="0.84")
    assert engine.positions["market-1"].exit_order_price == Decimal("0.78")

    # Sellers come back to 0.95: no repricing any more -> target back to 0.99,
    # and a bid at 0.85 must NOT be taken (it is above the floor but the
    # position is no longer in stop mode).
    _cycle(engine, start + timedelta(seconds=30), max_c=Decimal(20), bid="0.85", ask="0.95")
    position = engine.positions["market-1"]
    assert position.exit_order_price == Decimal("0.99")
    assert not engine.closed_trades
